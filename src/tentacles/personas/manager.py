"""Persona initialization, feedback, evolution, and versioned edit lifecycle."""
from __future__ import annotations

import logging

import yaml

from datetime import datetime
from typing import Any, Awaitable, Callable

from tentacles.asyncutil import run_store_call
from tentacles.config import AppConfig
from tentacles.diagnostics import configured_secrets
from tentacles.errors import ConfigError, Conflict, NotFound, UpstreamError
from tentacles.llm.registry import ModelRegistry
from tentacles.llm.json import extract_json
from tentacles.llm.types import UsageTotals
from tentacles.net import HttpPool
from tentacles.personas.evidence import EnrichmentStats, SourceMeta, enrich_feedback_evidence
from tentacles.personas.evolution import run_evolution_pipeline
from tentacles.personas.tags import parse_tags, tag_messages
from tentacles.personas.models import FeedbackView, PersonaEdit, PersonaProposal, PersonaSeed, PersonaUpdate, PersonaView, persona_name, keywords
from tentacles.runs import RunLifecycle, RunOperation
from tentacles.store import RunWriter, Store
from tentacles.timeutil import parse_duration, to_utc


log = logging.getLogger(__name__)


def _source_meta_map(config: AppConfig) -> dict[str, SourceMeta]:
    result: dict[str, SourceMeta] = {}
    for spec in config.sources:
        opts = spec.options
        raw_proxy = opts.get('proxy')
        proxy = raw_proxy if isinstance(raw_proxy, str) else None
        raw_preset = opts.get('preset')
        preset = raw_preset if isinstance(raw_preset, str) else ''
        result[spec.id] = SourceMeta(
            source_id=spec.id,
            kind=spec.type,
            name=spec.name or spec.id,
            preset=preset,
            proxy=proxy,
        )
    return result


def _expected_version(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
        raise ConfigError('expected persona version must be a nonnegative int64')
    return value


class PersonaManager:
    def __init__(self, store: Store, models: ModelRegistry, clock: Callable[[], datetime],
                 config: AppConfig | PersonaUpdate, *,
                 http: HttpPool | None = None,
                 check_public_hosts: bool = True):
        self._store, self._models, self._clock = store, models, clock
        if isinstance(config, AppConfig):
            self._update = config.persona_update
            self._sources = _source_meta_map(config)
        else:
            self._update = config
            self._sources = {}
        self._http = http
        self._check_public_hosts = check_public_hosts
        self._runs = RunLifecycle(store, clock)

    def reload_config(self, config: AppConfig, models: ModelRegistry) -> None:
        self._models = models
        self._update = config.persona_update
        self._sources = _source_meta_map(config)
        self._runs.set_secrets(configured_secrets(config))
        self.seed(config)

    def seed(self, config: AppConfig) -> None:
        def loader(name: str, seed: PersonaSeed) -> Callable[[], PersonaView]:
            def load() -> PersonaView:
                profile = seed.profile
                if seed.profile_file is not None:
                    path = config.resolve(seed.profile_file)
                    try:
                        profile = path.read_text(encoding='utf-8')
                    except (OSError, UnicodeError):
                        raise ConfigError(f'personas.{name}.profile_file: cannot read UTF-8 profile file {path}') from None
                assert profile is not None
                return PersonaView(name=name, version=1, profile=profile, include=seed.include,
                                   exclude=seed.exclude, hard_exclude=seed.hard_exclude, source='seed', note=seed.note,
                                   created_at=to_utc(self._clock()))
            return load
        self._store.seed_personas([(name, loader(name, seed)) for name, seed in config.personas.items()])

    def list_personas(self) -> list[PersonaView]:
        return self._store.list_personas()

    def get(self, name: str, version: int | None = None) -> PersonaView:
        name = persona_name(name)
        if version is not None and (type(version) is not int or not 1 <= version <= 2**63 - 1):
            raise ConfigError('persona version must be a positive int64')
        view = self._store.get_persona(name, version)
        if view is None:
            raise NotFound(f'persona {name!r} or requested version does not exist')
        return view

    def history(self, name: str) -> list[PersonaView]:
        name = persona_name(name)
        rows = self._store.persona_history(name)
        if not rows:
            raise NotFound(f'unknown persona {name!r}')
        return rows

    def export(self, name: str, version: int | None = None) -> str:
        return yaml.safe_dump(self.get(name, version).model_dump(mode='json'),
                              allow_unicode=True, sort_keys=False)

    def submit_feedback(self, item_id: str, *, rating: int, persona: str | None = None,
                        note: str = '') -> FeedbackView:
        if type(rating) is not int or rating not in (-1, 1):
            raise ConfigError('feedback rating must be +1 or -1')
        name = self._feedback_target(item_id, persona)
        return self._store.submit_feedback(item_id, name, rating, note, self._clock())

    def get_feedback(self, item_id: str, *, persona: str | None = None) -> FeedbackView | None:
        name = self._feedback_target(item_id, persona)
        return self._store.get_feedback(item_id, name)

    def _feedback_target(self, item_id: str, name: str | None) -> str:
        """Validate the item before selecting its Persona, without loading display details."""
        if not self._store.item_exists(item_id):
            raise NotFound(f"unknown item {item_id!r}")
        if name is None:
            personas = self.list_personas()
            name = personas[0].name if len(personas) == 1 else 'default'
        return self.get(name).name

    async def rollback(self, name: str, version: int, note: str | None = None,
                       expected_version: int | None = None) -> PersonaView:
        old = self.get(name, version)
        edit = PersonaEdit(name=old.name, profile=old.profile, tags=old.tags,
                           include_replace=old.include, exclude_replace=old.exclude,
                           hard_exclude_replace=old.hard_exclude,
                           source='rollback', expected_version=_expected_version(expected_version), note=note if note is not None else f'rollback to version {version}',
                           tag_status='skipped', run_stats={'rollback_from': version})
        return await self._save(edit)

    async def set(self, name: str, *, profile: str | None = None, skip_tags: bool = False,
                  include_add: list[str] | None = None, include_remove: list[str] | None = None,
                  exclude_add: list[str] | None = None, exclude_remove: list[str] | None = None,
                  hard_exclude_add: list[str] | None = None, hard_exclude_remove: list[str] | None = None,
                  note: str | None = None, expected_version: int | None = None) -> PersonaView:
        if (profile is None and note is None
                and not any((include_add, include_remove, exclude_add, exclude_remove,
                             hard_exclude_add, hard_exclude_remove))):
            raise ConfigError('provide a profile, keyword change, or note')
        try:
            edit = PersonaEdit(name=persona_name(name), profile=profile, note=note or '',
                               expected_version=_expected_version(expected_version),
                               include_add=keywords(include_add or []), include_remove=keywords(include_remove or []),
                               exclude_add=keywords(exclude_add or []), exclude_remove=keywords(exclude_remove or []),
                               hard_exclude_add=keywords(hard_exclude_add or []),
                               hard_exclude_remove=keywords(hard_exclude_remove or []),
                               tag_status='skipped' if skip_tags else 'unchanged')
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        return await self._save(edit, prepare=self._extract_tags if profile is not None and not skip_tags else None)

    async def evolve(self, name: str, *, instruction: str = '', dry_run: bool = False,
                     expected_version: int | None = None, use_feedback: bool = True) -> PersonaProposal | PersonaView:
        current = self.get(name)
        expected_version = _expected_version(expected_version)
        if expected_version is not None and expected_version != current.version:
            raise Conflict('persona changed; refresh before generating a proposal')
        instruction = instruction.strip()
        if type(use_feedback) is not bool:
            raise ConfigError('use_feedback must be a boolean')
        feedback = []
        if use_feedback:
            now = to_utc(self._clock())
            feedback = await run_store_call(self._store.eligible_feedback, current.name,
                now - parse_duration(self._update.feedback_window), now, self._update.max_feedback)
        if not instruction and not feedback:
            raise ConfigError('provide an instruction or eligible feedback')
        edit = PersonaEdit(name=current.name, expected_version=current.version, source='llm', tag_status='ok')

        proposal: PersonaProposal | None = None

        async def prepare(edit: PersonaEdit, metrics: UsageTotals) -> None:
            nonlocal proposal
            model = self._models.resolve('persona')
            chat = self._models.chat(model)
            context_window = chat.spec.context_window or self._update.context_window
            enriched: list[dict[str, Any]] = []
            enrichment_stats = EnrichmentStats()
            if feedback:
                enriched, enrichment_stats = await enrich_feedback_evidence(
                    feedback,
                    store=self._store,
                    models=self._models,
                    http=self._http,
                    sources=self._sources,
                    update=self._update,
                    now=to_utc(self._clock()),
                    metrics=metrics,
                    check_public_hosts=self._check_public_hosts,
                )
            proposal = await run_evolution_pipeline(
                chat,
                current=current,
                instruction=instruction,
                enriched_feedback=enriched,
                profile_limit=self._update.max_profile_chars,
                context_window=context_window,
                enrichment_stats=enrichment_stats,
                metrics=metrics,
            )
            self._proposal_edit(proposal, edit)

        if dry_run:
            await prepare(edit, UsageTotals())
            assert proposal is not None
            return proposal
        return await self._save(edit, prepare=prepare)

    async def apply(self, value: PersonaProposal | dict[str, Any]) -> PersonaView:
        try:
            # Validate even model instances: callers may have mutated them after construction.
            proposal = PersonaProposal.model_validate(value.model_dump() if isinstance(value, PersonaProposal) else value)
            proposal.check_profile_length(self._update.max_profile_chars)
        except ValueError:
            raise ConfigError('invalid persona proposal') from None
        self.get(proposal.name)
        edit = PersonaEdit(name=proposal.name, expected_version=proposal.base_version, source='llm', tag_status='ok')
        self._proposal_edit(proposal, edit)
        return await self._save(edit)

    @staticmethod
    def _proposal_edit(proposal: PersonaProposal, edit: PersonaEdit) -> None:
        edit.profile, edit.tags = proposal.profile, proposal.tags
        edit.include_replace, edit.exclude_replace = proposal.include, proposal.exclude
        # An absent hard_exclude (`None`) preserves the stored set; only an
        # explicit [] replaces it with nothing.
        edit.hard_exclude_replace = proposal.hard_exclude
        edit.note = proposal.summary
        edit.run_stats['feedback_count'] = proposal.feedback_count
        if proposal.analysis is not None:
            edit.run_stats.update(
                batch_count=proposal.analysis.batch_count,
                reduce_rounds=proposal.analysis.reduce_rounds,
                links_selected=proposal.analysis.links_selected,
                links_fetched=proposal.analysis.links_fetched,
                links_cached=proposal.analysis.links_cached,
                links_failed=proposal.analysis.links_failed,
            )

    async def _save(self, edit: PersonaEdit, *,
                    prepare: Callable[[PersonaEdit, UsageTotals], Awaitable[None]] | None = None) -> PersonaView:
        view: PersonaView | None = None

        async def work(op: RunOperation) -> None:
            op.stats = edit.run_stats
            if prepare is not None:
                await prepare(edit, op.metrics)

            def save(writer: RunWriter) -> None:
                nonlocal view
                view = writer.save_persona(edit)
                op.stats.update(version=view.version, tag_status=view.tag_status, tag_error=view.tag_error)

            # Tag extraction degradation is a saved Persona, not a failed edit.
            await op.commit(save, error=edit.tag_error, status='ok')

        await self._runs.execute(('persona', edit.name), work,
                                 failure_message='persona edit failed', raise_errors=True)
        assert view is not None
        return view

    async def _extract_tags(self, edit: PersonaEdit, metrics: UsageTotals) -> None:
        old = await run_store_call(self._store.get_persona, edit.name)
        version = old.version if old else 0
        if edit.expected_version is not None and edit.expected_version != version:
            raise Conflict('persona changed; refresh before extracting tags')
        edit.expected_version = version
        if old is not None and edit.profile == old.profile:
            return
        assert edit.profile is not None
        old_tags = old.tags if old else []
        system, messages = tag_messages(edit.profile, old_tags)
        try:
            name = self._models.resolve('persona')
            result = await self._models.chat(name).complete(messages, system=system, on_completion=metrics.record)
            edit.tags = parse_tags(extract_json(result.text), old_tags)
            edit.tag_status = 'ok'
        except Exception as exc:
            # Do not echo prompts, model output or HTTP error bodies into persona history.
            edit.tag_status = 'error'
            edit.tag_error = f'tag extraction failed ({type(exc).__name__}); previous tags retained'
            log.warning('persona tag extraction failed (%s)', type(exc).__name__)
