"""Tests for BifrostConfig and ProviderConfig."""

from __future__ import annotations

from pathlib import Path

import pytest

from bifrost.__main__ import _load_config
from bifrost.auth import AuthMode
from bifrost.config import BifrostConfig, ProviderConfig, RoutingStrategy

_FAILOVER_REMOVED = "'failover' was removed.*exactly one provider.*direct"


class TestProviderConfig:
    def test_api_key_from_env(self, monkeypatch):
        monkeypatch.setenv("MY_KEY", "secret-123")
        cfg = ProviderConfig(api_key_env="MY_KEY")
        assert cfg.api_key == "secret-123"

    def test_api_key_missing_env(self):
        cfg = ProviderConfig(api_key_env="NONEXISTENT_KEY_12345")
        assert cfg.api_key == ""

    def test_api_key_no_env_var(self):
        cfg = ProviderConfig()
        assert cfg.api_key == ""

    def test_defaults(self):
        cfg = ProviderConfig()
        assert cfg.base_url == ""
        assert cfg.models == []
        assert cfg.timeout == 120.0
        assert cfg.chat_template_kwargs == {}

    def test_chat_template_kwargs_from_config(self):
        cfg = ProviderConfig.model_validate(
            {"chat_template_kwargs": {"force_nonempty_content": True}}
        )

        assert cfg.chat_template_kwargs == {"force_nonempty_content": True}


class TestBifrostConfig:
    def test_resolve_alias_known(self):
        cfg = BifrostConfig(aliases={"fast": "claude-haiku-4-5-20251001"})
        assert cfg.resolve_alias("fast") == "claude-haiku-4-5-20251001"

    def test_resolve_alias_passthrough(self):
        cfg = BifrostConfig(aliases={"fast": "claude-haiku-4-5-20251001"})
        assert cfg.resolve_alias("gpt-4o") == "gpt-4o"

    def test_muse_models_resolve_to_skuld_muse_definition(self):
        # Every Muse Spark id must be registered with session_definition=skuldMuse, or a
        # forge session created for one of them falls back to the platform default
        # runtime and no Muse MSP worker ever spawns (the Grok lesson, applied up front).
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        models = _default_models()
        for model_id in ("muse-spark-1.3", "muse-spark-1.2", "muse-spark-1.3-contributor"):
            muse = next((m for m in models if m.id == model_id), None)
            assert muse is not None, f"{model_id} missing from default model catalog"
            assert muse.session_definition == "skuldMuse"
            assert muse.vendor == "meta"
        default = next(m for m in models if m.id == "muse-spark-1.3")
        assert default.tier == ManagedModelTier.FRONTIER

    def test_fable_entry_is_fable_5_1(self):
        # The Fable row is Claude Fable 5.1 (Damien, 2026-09-02). Fable 5 stays served by
        # Anthropic, so an old client sending `claude-fable-5` still works — it is just no
        # longer the catalogue's Fable entry.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        models = _default_models()
        fable = next((m for m in models if m.id == "claude-fable-5-1"), None)
        assert fable is not None, "claude-fable-5-1 missing from default model catalog"
        assert fable.name == "Claude Fable 5.1"
        assert fable.session_definition == "skuldClaudeInteractive"
        assert fable.tier == ManagedModelTier.FRONTIER
        assert not [m for m in models if m.id == "claude-fable-5"], (
            "claude-fable-5 must not remain as a second Fable row"
        )

    def test_fable_5_2_joins_at_high_effort(self):
        # Claude Fable 5.2 (2026-11-09) is listed next to Fable 5.1, which stays for the
        # sessions already on it; Opus 5.5 stays the default (LEX-2021). Fable 5.2's own
        # default effort is high.
        from bifrost.config import _default_models
        from bifrost.pricing import BUILTIN_PRICING
        from niuu.domain.model_catalog import ManagedModelTier
        from volundr.config import SessionUsageConfig

        models = _default_models()
        fable = next((m for m in models if m.id == "claude-fable-5-2"), None)
        assert fable is not None, "claude-fable-5-2 missing from default model catalog"
        assert fable.name == "Claude Fable 5.2"
        assert fable.session_definition == "skuldClaudeInteractive"
        assert fable.tier == ManagedModelTier.FRONTIER
        assert fable.effort_levels == ["low", "medium", "high", "xhigh", "max"]
        assert fable.default_effort == "high"
        assert {m.id for m in models} >= {"claude-fable-5-1", "claude-opus-5-5"}
        price = BUILTIN_PRICING["claude-fable-5-2"]
        assert (price.input_per_million, price.output_per_million) == (8.0, 40.0)
        assert (price.cache_creation_per_million, price.cache_read_per_million) == (10.0, 0.2)
        assert SessionUsageConfig().model_windows["claude-fable-5-2"] == 1_000_000

    def test_opus_entry_is_opus_5_5(self):
        # Claude Opus 5.5 (2026-09-22) stays the default Claude model, with Opus 5.6 listed
        # beside it. Older Opus ids stay served by Anthropic; they just no longer appear
        # as choices here.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        models = _default_models()
        opus = next((m for m in models if m.id == "claude-opus-5-5"), None)
        assert opus is not None, "claude-opus-5-5 missing from default model catalog"
        assert opus.name == "Claude Opus 5.5"
        assert opus.session_definition == "skuldClaudeInteractive"
        assert opus.tier == ManagedModelTier.FRONTIER
        assert opus.effort_levels == ["low", "medium", "high", "xhigh", "max"]
        assert opus.default_effort == "xhigh"
        assert [m.id for m in models if m.id.startswith("claude-opus")] == [
            "claude-opus-5-6",
            "claude-opus-5-5",
        ]

    def test_claude_5_6_models_are_listed_beside_the_older_ones(self):
        # Claude Opus 5.6 and Sonnet 5.6 (2026-12-21, Claude Code 2.1.354+) accept all five
        # effort levels. Sonnet 5 stays: running sessions and saved launch specs name it.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        models = {m.id: m for m in _default_models()}
        opus, sonnet = models["claude-opus-5-6"], models["claude-sonnet-5-6"]
        assert (opus.name, opus.tier) == ("Claude Opus 5.6", ManagedModelTier.FRONTIER)
        assert (sonnet.name, sonnet.tier) == ("Claude Sonnet 5.6", ManagedModelTier.BALANCED)
        for model in (opus, sonnet):
            assert model.vendor == "anthropic"
            assert model.session_definition == "skuldClaudeInteractive"
            assert model.effort_levels == ["low", "medium", "high", "xhigh", "max"]
            assert model.default_effort == "xhigh"
        assert "claude-sonnet-5" in models

    def test_codex_catalog_preserves_astra_sol_and_terra(self):
        # Astra is the default Codex model (Damien, 2026-09-05). GPT-6 Sol and Luna
        # (2026-09-22) join it; GPT-5.6 Sol and Terra stay for existing launches.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        models = _default_models()
        astra = next((m for m in models if m.id == "gpt-6-astra"), None)
        assert astra is not None, "gpt-6-astra missing from default model catalog"
        assert astra.name == "GPT-6 Astra"
        assert astra.vendor == "openai"
        assert astra.session_definition == "skuldCodex"
        assert astra.tier == ManagedModelTier.FRONTIER
        assert astra.supports_tools and astra.supports_thinking
        sol = next((m for m in models if m.id == "gpt-5.6-sol"), None)
        assert sol is not None, "gpt-5.6-sol must stay in the catalogue"
        assert sol.session_definition == "skuldCodex"
        openai_ids = [m.id for m in models if m.session_definition == "skuldCodex"]
        assert openai_ids == [
            "gpt-6.3-astra",
            "gpt-6.2-astra",
            "gpt-6-astra",
            "gpt-6.2-sol",
            "gpt-6-sol",
            "gpt-6-luna",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
        ], f"Codex catalogue must list GPT-6 and keep GPT-5.6 Sol/Terra, got {openai_ids}"
        assert next(m for m in models if m.id == "gpt-5.6-terra").session_definition == "skuldCodex"

    def test_gpt_6_sol_and_luna_use_codex_effort_vocabulary(self):
        # Codex 0.157.0's bundled metadata: Sol accepts low..max plus ultra, Luna
        # tops out at max.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        by_id = {m.id: m for m in _default_models()}
        sol = by_id["gpt-6-sol"]
        luna = by_id["gpt-6-luna"]
        assert sol.name == "GPT-6 Sol"
        assert sol.tier == ManagedModelTier.FRONTIER
        assert sol.effort_levels == ["low", "medium", "high", "xhigh", "max", "ultra"]
        assert luna.name == "GPT-6 Luna"
        assert luna.tier == ManagedModelTier.BALANCED
        assert luna.effort_levels == ["low", "medium", "high", "xhigh", "max"]
        assert sol.default_effort == luna.default_effort == "xhigh"

    def test_gpt_6_3_astra_offers_high_xhigh_and_ultra(self):
        # Codex 0.177.3's bundled metadata lists low..max plus ultra for GPT-6.3 Astra.
        from bifrost.config import _default_models

        astra = next(m for m in _default_models() if m.id == "gpt-6.3-astra")
        assert astra.name == "GPT-6.3 Astra"
        assert astra.session_definition == "skuldCodex"
        assert astra.effort_levels == ["low", "medium", "high", "xhigh", "max", "ultra"]
        assert astra.default_effort == "xhigh"
        assert astra.cost_per_million_tokens == 40.0

    def test_gpt_6_2_astra_offers_high_xhigh_and_ultra(self):
        from bifrost.config import _default_models

        astra = next(m for m in _default_models() if m.id == "gpt-6.2-astra")
        assert astra.name == "GPT-6.2 Astra"
        assert astra.session_definition == "skuldCodex"
        assert astra.effort_levels == ["low", "medium", "high", "xhigh", "max", "ultra"]
        assert astra.default_effort == "xhigh"

    def test_gpt_6_2_sol_offers_codex_efforts_up_to_ultra(self):
        # Codex 0.172.0's bundled metadata lists low..max plus ultra for GPT-6.2 Sol.
        from bifrost.config import _default_models
        from niuu.domain.model_catalog import ManagedModelTier

        sol = next(m for m in _default_models() if m.id == "gpt-6.2-sol")
        assert sol.name == "GPT-6.2 Sol"
        assert sol.session_definition == "skuldCodex"
        assert sol.tier == ManagedModelTier.FRONTIER
        assert sol.effort_levels == ["low", "medium", "high", "xhigh", "max", "ultra"]
        assert sol.default_effort == "xhigh"

    def test_grok_models_resolve_to_skuld_grok_definition(self):
        # Regression: every Grok model must be registered in the managed-model
        # catalog with session_definition=skuldGrok. Otherwise a forge session
        # created by model alone (no explicit definition) fails the catalog
        # lookup in ForgeService._resolve_session_definition and falls back to
        # the default skuldClaude definition — provisioning the Claude transport
        # for a Grok session, so no grok ACP worker ever spawns.
        #
        # The ids are the ones `grok models` actually serves. This test used to
        # name "grok-build", which the CLI has never served: it rejects the id
        # outright, so every Grok session died at its first prompt while this
        # test stayed green. Ids here must track the live catalogue.
        models = BifrostConfig().models
        assert [m.id for m in models if m.session_definition == "skuldGrok"] == [
            "grok-4.7",
            "grok-4.6",
        ]
        for model_id in ("grok-4.7", "grok-4.6"):
            grok = next((m for m in models if m.id == model_id), None)
            assert grok is not None, f"{model_id} missing from default model catalog"
            assert grok.session_definition == "skuldGrok"
            assert grok.vendor == "xai"
            assert grok.supports_tools and grok.supports_thinking
            assert grok.effort_levels == ["low", "medium", "high", "xhigh"]
            assert grok.default_effort == "xhigh"
        assert not [m for m in models if m.id == "grok-build"], (
            "grok-build is not a real model id and must not reappear in the catalogue"
        )

    def test_gemini_models_route_to_the_antigravity_session(self):
        # Base ids, as `agy models` lists them without the effort suffix; the session
        # adds the chosen effort. Each level here is one `agy models` lists.
        models = BifrostConfig().models
        gemini = {m.id: m for m in models if m.session_definition == "skuldGemini"}
        assert list(gemini) == ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        for model in gemini.values():
            assert model.vendor == "google"
            assert model.supports_tools and model.supports_thinking
        assert gemini["gemini-4-neon"].effort_levels == ["low", "medium", "high", "xhigh"]
        assert gemini["gemini-4-carbon"].effort_levels == ["low", "medium", "high"]
        assert gemini["gemini-4-carbon"].default_effort == "high"

    def test_provider_for_model_found(self):
        cfg = BifrostConfig(
            providers={
                "openai": ProviderConfig(models=["gpt-4o", "gpt-4o-mini"]),
                "anthropic": ProviderConfig(models=["claude-sonnet-4-20250514"]),
            }
        )
        assert cfg.provider_for_model("gpt-4o") == "openai"
        assert cfg.provider_for_model("claude-sonnet-4-20250514") == "anthropic"

    def test_provider_for_model_not_found(self):
        cfg = BifrostConfig(providers={"openai": ProviderConfig(models=["gpt-4o"])})
        assert cfg.provider_for_model("unknown-model") is None

    def test_effective_base_url_from_config(self):
        cfg = BifrostConfig(
            providers={"openai": ProviderConfig(base_url="https://custom.openai.com")}
        )
        assert cfg.effective_base_url("openai") == "https://custom.openai.com"

    def test_effective_base_url_default_anthropic(self):
        cfg = BifrostConfig(providers={"anthropic": ProviderConfig()})
        assert cfg.effective_base_url("anthropic") == "https://api.anthropic.com"

    def test_effective_base_url_default_openai(self):
        cfg = BifrostConfig(providers={"openai": ProviderConfig()})
        assert cfg.effective_base_url("openai") == "https://api.openai.com"

    def test_effective_base_url_default_ollama(self):
        cfg = BifrostConfig(providers={"ollama": ProviderConfig()})
        assert cfg.effective_base_url("ollama") == "http://localhost:11434"

    def test_effective_base_url_unknown_provider(self):
        cfg = BifrostConfig()
        assert cfg.effective_base_url("mystery") == ""

    def test_defaults(self):
        cfg = BifrostConfig()
        assert cfg.routing_strategy == RoutingStrategy.DIRECT
        assert cfg.host == "0.0.0.0"
        assert cfg.port == 8088
        assert cfg.providers == {}
        assert cfg.aliases == {}

    def test_routing_strategy_field(self):
        cfg = BifrostConfig(routing_strategy=RoutingStrategy.ROUND_ROBIN)
        assert cfg.routing_strategy == RoutingStrategy.ROUND_ROBIN

    def test_failover_strategy_is_refused_with_the_removal_message(self):
        with pytest.raises(ValueError, match=_FAILOVER_REMOVED):
            BifrostConfig.model_validate({"routing_strategy": "failover"})

    def test_failover_in_model_routing_strategies_is_refused(self):
        with pytest.raises(ValueError, match=_FAILOVER_REMOVED):
            BifrostConfig.model_validate({"model_routing_strategies": {"m1": "failover"}})

    def test_failover_is_not_a_routing_strategy_member(self):
        assert "failover" not in {strategy.value for strategy in RoutingStrategy}

    def test_routing_strategy_from_string(self):
        cfg = BifrostConfig.model_validate({"routing_strategy": "cost_optimised"})
        assert cfg.routing_strategy == RoutingStrategy.COST_OPTIMISED

    def test_providers_for_model_returns_all_matching(self):
        cfg = BifrostConfig(
            providers={
                "a": ProviderConfig(models=["gpt-4o"]),
                "b": ProviderConfig(models=["gpt-4o", "gpt-4o-mini"]),
                "c": ProviderConfig(models=["claude-sonnet-4-20250514"]),
            }
        )
        providers = cfg.providers_for_model("gpt-4o")
        assert providers == ["a", "b"]

    def test_providers_for_model_empty_when_none_match(self):
        cfg = BifrostConfig(providers={"a": ProviderConfig(models=["gpt-4o"])})
        assert cfg.providers_for_model("unknown") == []

    def test_cost_per_token_default(self):
        cfg = ProviderConfig()
        assert cfg.cost_per_token == 0.0

    def test_latency_ewma_alpha_default(self):
        cfg = BifrostConfig()
        assert cfg.latency_ewma_alpha == 0.2

    def test_latency_ewma_alpha_configurable(self):
        cfg = BifrostConfig.model_validate({"latency_ewma_alpha": 0.5})
        assert cfg.latency_ewma_alpha == 0.5

    def test_full_config(self):
        cfg = BifrostConfig.model_validate(
            {
                "providers": {
                    "anthropic": {
                        "api_key_env": "ANTHROPIC_API_KEY",
                        "models": ["claude-sonnet-4-20250514"],
                    },
                    "openai": {
                        "api_key_env": "OPENAI_API_KEY",
                        "models": ["gpt-4o"],
                    },
                    "ollama": {
                        "base_url": "http://localhost:11434",
                        "models": ["llama3.1:8b"],
                    },
                },
                "aliases": {
                    "fast": "claude-haiku-4-5-20251001",
                    "balanced": "claude-sonnet-4-20250514",
                    "local": "llama3.1:8b",
                },
            }
        )
        assert len(cfg.providers) == 3
        assert len(cfg.aliases) == 3
        assert cfg.provider_for_model("gpt-4o") == "openai"
        assert cfg.resolve_alias("local") == "llama3.1:8b"


# ---------------------------------------------------------------------------
# Pi-mode config
# ---------------------------------------------------------------------------

#: Absolute path to the Pi-mode example config shipped in the repo root.
_PI_CONFIG = Path(__file__).parents[2] / "examples" / "bifrost-pi.yaml"


class TestPiModeConfig:
    """Verify that BifrostConfig boots cleanly with only Ollama configured."""

    def test_pi_example_file_exists(self):
        assert _PI_CONFIG.exists(), "examples/bifrost-pi.yaml must exist"

    def test_pi_config_loads_without_error(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert isinstance(cfg, BifrostConfig)

    def test_pi_config_single_ollama_provider(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert list(cfg.providers.keys()) == ["ollama"]

    def test_pi_config_no_cloud_api_keys(self):
        cfg = _load_config(str(_PI_CONFIG))
        for provider in cfg.providers.values():
            assert provider.api_key_env == "", (
                "Pi-mode config must not reference any cloud API key env vars"
            )

    def test_pi_config_ollama_default_base_url(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.effective_base_url("ollama") == "http://localhost:11434"

    def test_pi_config_open_auth(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.auth_mode == AuthMode.OPEN

    def test_pi_config_direct_routing(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.routing_strategy == RoutingStrategy.DIRECT

    def test_pi_config_aliases_point_to_local_models(self):
        cfg = _load_config(str(_PI_CONFIG))
        fast = cfg.resolve_alias("fast")
        balanced = cfg.resolve_alias("balanced")
        best = cfg.resolve_alias("best")
        ollama_models = cfg.providers["ollama"].models
        assert fast in ollama_models, f"fast alias '{fast}' not in ollama models"
        assert balanced in ollama_models, f"balanced alias '{balanced}' not in ollama models"
        assert best in ollama_models, f"best alias '{best}' not in ollama models"

    def test_pi_config_provider_for_alias_resolves_to_ollama(self):
        cfg = _load_config(str(_PI_CONFIG))
        for alias in ("fast", "balanced", "best", "local"):
            canonical = cfg.resolve_alias(alias)
            provider = cfg.provider_for_model(canonical)
            assert provider == "ollama", (
                f"alias '{alias}' → '{canonical}' should route to ollama, got {provider!r}"
            )

    def test_pi_config_sqlite_usage_store(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.usage_store.adapter == "sqlite"

    def test_pi_config_localhost_binding(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.host == "127.0.0.1"
        assert cfg.port == 8088

    def test_pi_config_ollama_free_cost(self):
        cfg = _load_config(str(_PI_CONFIG))
        assert cfg.providers["ollama"].cost_per_token == 0.0


class TestPatModeRequiresRevocationDecision:
    """BifrostConfig._pat_mode_requires_revocation_decision — auth_mode: pat

    must not silently run with no revocation check; the operator must
    configure a real check or explicitly opt out.
    """

    def test_default_pat_revocation_with_pat_mode_raises(self):
        import pytest

        with pytest.raises(ValueError, match="pat_revocation"):
            BifrostConfig(auth_mode=AuthMode.PAT)

    def test_explicit_enabled_false_is_accepted(self):
        cfg = BifrostConfig(auth_mode=AuthMode.PAT, pat_revocation={"enabled": False})
        assert cfg.pat_revocation.enabled is False

    def test_configured_adapter_is_accepted_even_with_enabled_defaulted_true(self):
        cfg = BifrostConfig(
            auth_mode=AuthMode.PAT,
            pat_revocation={"adapter": "niuu.adapters.remote_pats.RemotePATValidator"},
        )
        assert cfg.pat_revocation.adapter

    def test_non_pat_modes_are_unaffected(self):
        BifrostConfig(auth_mode=AuthMode.OPEN)  # must not raise
        BifrostConfig(auth_mode=AuthMode.MESH)  # must not raise
        BifrostConfig(auth_mode=AuthMode.OIDC)  # must not raise


def test_every_claude_model_defaults_to_claude_code_interactive():
    # Claude sessions run Claude Code interactive (tmux) by default on every Forge.
    from bifrost.config import _default_models

    claude = [m for m in _default_models() if m.vendor == "anthropic"]
    assert claude
    assert {m.session_definition for m in claude} == {"skuldClaudeInteractive"}
