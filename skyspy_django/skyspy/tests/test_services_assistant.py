"""
Tests for the LLM assistant (tools + agent glue).

No live model is needed: tool wrappers are tested against the real services,
agent helpers against synthetic step traces, and gating/degradation against
settings. Full agent-loop behavior (tool selection by a real model) is covered
by the e2e verification in the plan, not here.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from skyspy.services.assistant import agent, tools

# ---------------------------------------------------------------------------
# Tool wrappers — every tool returns a valid, compact JSON string and never raises
# ---------------------------------------------------------------------------


class TestToolShapes:
    def test_no_arg_and_hours_tools_return_json(self, db):
        for fn in [
            tools.platform_activity,
            tools.safety_summary,
            tools.flight_patterns,
            tools.geographic_breakdown,
            tools.time_comparison,
            tools.acars_summary,
            tools.collection_stats,
            tools.live_traffic_summary,
        ]:
            out = fn() if fn.__name__ in ("time_comparison", "collection_stats", "live_traffic_summary") else fn(24)
            assert isinstance(out, str), fn.__name__
            json.loads(out)  # must parse

    def test_search_tools_return_json(self, db):
        assert json.loads(tools.lookup_airframe("ABC123")) is not None
        assert json.loads(tools.lookup_route("AAL100")) is not None
        assert json.loads(tools.find_sightings("ABC123", 24)) is not None
        assert json.loads(tools.find_safety_events(24)) is not None
        assert json.loads(tools.find_incidents("N12345")) is not None
        assert json.loads(tools.semantic_airframe_search("trust owned jet", 3)) is not None

    def test_new_insight_tools_return_json(self, db):
        # Correlation: no fields → matrix; both fields → scatter; bad field → error.
        assert json.loads(tools.metric_correlations()) is not None
        assert json.loads(tools.metric_correlations("altitude_baro", "distance_nm", 24)) is not None
        assert "error" in json.loads(tools.metric_correlations("bogus", "distance_nm"))
        # Detection tools resolve identifiers; unknown ones return a clean error.
        assert "error" in json.loads(tools.aircraft_track("ZZZZZZ"))
        assert "error" in json.loads(tools.identify_law_enforcement("ZZZZZZ"))
        assert json.loads(tools.threat_assessment()) is not None
        assert json.loads(tools.semantic_event_search("close proximity conflict", 3)) is not None

    def test_plot_tracks_renders_multi_aircraft(self, db):
        from skyspy.tests.factories import AircraftSightingFactory

        # No identifiers, or only unresolvable/untracked ones → clean error.
        assert "error" in json.loads(tools.plot_tracks(""))
        assert "error" in json.loads(tools.plot_tracks("ZZZZZZ"))

        # Two aircraft with stored positions → one coloured track each.
        for i in range(6):
            AircraftSightingFactory(icao_hex="ABC123", latitude=47.0 + i * 0.01, longitude=-122.0 + i * 0.01)
            AircraftSightingFactory(icao_hex="DEF456", latitude=48.0 + i * 0.01, longitude=-123.0 + i * 0.01)
        data = json.loads(tools.plot_tracks("ABC123, DEF456", 24))
        assert data["count"] == 2
        assert set(data["tracks"]) == {"ABC123", "DEF456"}
        pts = data["tracks"]["ABC123"]["pts"]
        # Compact [lat, lon, alt] points, at least a two-point line to draw.
        assert len(pts) >= 2 and len(pts[0]) == 3
        assert data["view"] == "fit"

        # A resolvable-but-untracked hex alongside a real one is reported (in
        # no_track), and an unresolvable token lands in unresolved — neither fatal.
        mixed = json.loads(tools.plot_tracks("ABC123, AAAAAA, ZZZZZZ", 24))
        assert mixed["count"] == 1
        assert mixed["no_track"] == ["AAAAAA"] and mixed["unresolved"] == ["ZZZZZZ"]

    def test_aviation_reference_tools_return_json(self, db):
        # New aviation-context tools: valid JSON and clean gating on an empty DB.
        assert json.loads(tools.decode_squawk("7700"))["category"] == "emergency"
        assert json.loads(tools.military_reference()) is not None
        assert "error" in json.loads(tools.identify_military("ZZZZZZ"))
        assert json.loads(tools.nearby_navaids()) is not None
        assert "error" in json.loads(tools.airspace_near())  # OpenAIP unconfigured in tests
        assert "error" in json.loads(tools.web_search("anything"))  # gated off by default
        assert (
            json.loads(tools.decode_aviation_text("metar", "KSEA 010153Z 18005KT 10SM FEW250 15/09 A3002")) is not None
        )
        assert json.loads(tools.elevation_at(47.0, -122.0)) is not None

    def test_dev_reference_tools_return_json(self, db):
        # REST index is generated from the live OpenAPI schema; filtering narrows it.
        full = json.loads(tools.rest_api_reference())
        assert full["endpoints"] and full["base_url"] == "/api/v1/"
        aircraft = json.loads(tools.rest_api_reference("aircraft"))
        assert aircraft["count"] <= full["count"]
        assert all("aircraft" in (e["path"] + (e["summary"] or "")).lower() for e in aircraft["endpoints"])
        # Socket.IO reference is curated; topic filter trims the catalogs.
        sock = json.loads(tools.socketio_reference())
        assert "positions:update" in sock["broadcast_events"]
        assert "aircraft-snapshot" in sock["request_types"]
        acars = json.loads(tools.socketio_reference("acars"))
        assert all("acars" in (k + v).lower() for k, v in acars["broadcast_events"].items())

    def test_location_and_schedule_tools_return_json(self, db):
        # All return valid JSON even with no cached weather/airspace data.
        assert json.loads(tools.weather_nearby()) is not None
        assert json.loads(tools.nearby_advisories()) is not None
        # Turbulence tool: valid JSON with an assessment + at-risk list even with
        # no advisories/PIREPs cached (defaults to the receiver location).
        turb = json.loads(tools.turbulence_forecast())
        assert "assessment" in turb
        assert turb["assessment"]["level"] == "none"
        assert turb["aircraft_at_risk_count"] == 0
        assert json.loads(tools.watched_aircraft())["count"] == 0
        # Unknown aircraft → clean error, not a crash.
        assert "error" in json.loads(tools.aircraft_dossier("ZZZZZZ"))
        # Schedule API is off in tests → a note, no quota spent.
        assert "error" in json.loads(tools.flight_schedule("UAL123"))

    def test_my_alert_rules_requires_user_and_is_owner_scoped(self, db):
        from django.contrib.auth import get_user_model

        from skyspy.models.alerts import AlertRule

        # Anonymous (no bound user) → explicit note, never another user's rules.
        assert "error" in json.loads(tools.my_alert_rules())

        User = get_user_model()
        mine = User.objects.create_user(username="alice", password="x")
        other = User.objects.create_user(username="bob", password="x")
        AlertRule.objects.create(name="mil", owner=mine, rule_type="military", operator="eq", value="true")
        AlertRule.objects.create(name="bobs", owner=other, rule_type="emergency", operator="eq", value="true")

        token = tools.set_current_user(mine)
        try:
            data = json.loads(tools.my_alert_rules())
        finally:
            tools.reset_current_user(token)
        assert data["count"] == 1 and data["rules"][0]["name"] == "mil"

    def test_resolve_to_hex_accepts_hex_and_us_tail(self, db):
        # A raw hex passes through; a US N-number resolves deterministically even
        # when the aircraft was never tracked and isn't in any DB.
        assert tools._resolve_to_hex("AC26D7") == "AC26D7"
        assert tools._resolve_to_hex("N882SD") == "AC26D7"
        assert tools._resolve_to_hex("not-a-plane") is None

    def test_lookup_airframe_resolves_tail_number(self, db):
        # The failing case: a tail must not be treated as an unknown ICAO hex.
        data = json.loads(tools.lookup_airframe("N882SD"))
        assert "error" not in data
        assert data["icao_hex"] == "AC26D7"

    def test_track_pattern_flags_orbit(self):
        # A closed loop (returns near its start after a long path) → orbit_or_loiter.
        import math

        loop = [
            {"lat": 34.0 + 0.05 * math.sin(t), "lon": -118.0 + 0.05 * math.cos(t), "vertical_rate": 0}
            for t in [i * math.pi / 6 for i in range(13)]
        ]
        assert tools._track_pattern(loop)["orbit_or_loiter"] is True
        # A straight departing line does not.
        line = [{"lat": 34.0 + 0.2 * i, "lon": -118.0, "vertical_rate": -4000} for i in range(6)]
        pat = tools._track_pattern(line)
        assert pat["orbit_or_loiter"] is False
        assert pat["rapid_descent"] is True

    def test_guard_converts_exceptions_to_error_json(self):
        # Force the underlying service to raise; the guard must return error JSON.
        with patch("skyspy.services.stats_cache.calculate_history_stats", side_effect=RuntimeError("boom")):
            out = tools.platform_activity(24)
        data = json.loads(out)
        assert "error" in data and data["tool"] == "platform_activity"

    def test_result_is_capped(self):
        big = {"x": "y" * 20000}
        out = tools._json(big)
        assert len(out) <= tools._MAX_RESULT_CHARS + 40
        assert "_truncated" in out

    def test_hours_clamped(self):
        assert tools._clamp_hours(99999) == 720
        assert tools._clamp_hours(0) == 1
        assert tools._clamp_hours("bad") == 24


class TestBusiestTails:
    """busiest_tails ranks aircraft by distinct flights (callsigns) and flight legs."""

    def test_empty_window_returns_no_results(self, db):
        data = json.loads(tools.busiest_tails(24))
        assert data["count"] == 0 and data["results"] == []

    def test_ranks_by_unique_flights_and_resolves_registration(self, db):
        from datetime import timedelta

        from django.utils import timezone

        from skyspy.models import AircraftSighting
        from skyspy.tests.factories import AircraftInfoFactory, AircraftSightingFactory

        now = timezone.now()
        # Tail A: three distinct callsigns, and a >15-min gap → 2 flight legs.
        AircraftInfoFactory(icao_hex="AAA111", registration="N111AA")
        for cs in ("AAL1", "AAL2", "AAL3"):
            AircraftSightingFactory(icao_hex="AAA111", callsign=cs)
        # Push the AAL1 sample 30 min back so the leg split sees a gap.
        first = AircraftSighting.objects.filter(icao_hex="AAA111", callsign="AAL1").first()
        AircraftSighting.objects.filter(pk=first.pk).update(timestamp=now - timedelta(minutes=30))

        # Tail B: a single callsign → one unique flight.
        AircraftInfoFactory(icao_hex="BBB222", registration="N222BB")
        for _ in range(2):
            AircraftSightingFactory(icao_hex="BBB222", callsign="SWA9")

        data = json.loads(tools.busiest_tails(24))
        assert data["count"] == 2
        top = data["results"][0]
        assert top["icao_hex"] == "AAA111"
        assert top["registration"] == "N111AA"
        assert top["unique_flights"] == 3
        assert top["flight_legs"] == 2  # AAL1 sample split off by the 30-min gap
        assert data["results"][1]["unique_flights"] == 1

    def test_limit_caps_results(self, db):
        from skyspy.tests.factories import AircraftSightingFactory

        for i in range(4):
            AircraftSightingFactory(icao_hex=f"C0000{i}", callsign=f"CS{i}")
        data = json.loads(tools.busiest_tails(24, limit=2))
        assert data["count"] == 2


# ---------------------------------------------------------------------------
# get_tools() — LangChain wrapping (requires langchain; skip if unavailable)
# ---------------------------------------------------------------------------


class TestGetTools:
    def test_wraps_all_functions_with_descriptions(self):
        pytest.importorskip("langchain_core")
        lc_tools = tools.get_tools()
        assert len(lc_tools) == len(tools.TOOL_FUNCS)
        names = {t.name for t in lc_tools}
        assert {"platform_activity", "semantic_airframe_search", "lookup_airframe"} <= names
        # Every tool exposes a non-empty description (the docstring the model reads).
        assert all(t.description for t in lc_tools)

    def test_compact_descriptions_are_shorter(self):
        pytest.importorskip("langchain_core")
        full = {t.name: t.description for t in tools.get_tools(compact=False)}
        compact = {t.name: t.description for t in tools.get_tools(compact=True)}
        assert full.keys() == compact.keys()
        # Compact keeps every tool but trims each multi-sentence docstring.
        assert all(d for d in compact.values())
        assert all(len(compact[n]) <= len(full[n]) for n in full)
        assert sum(len(d) for d in compact.values()) < sum(len(d) for d in full.values())

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_query_prunes_to_relevant_categories(self):
        pytest.importorskip("langchain_core")
        names = {t.name for t in tools.get_tools(query="what's the METAR at KLAX?")}
        # Weather category tools present; unrelated categories pruned.
        assert "airport_weather" in names
        assert "my_alert_rules" not in names and "socketio_reference" not in names
        # Always-on core survives routing.
        assert {"live_traffic_summary", "lookup_airframe"} <= names
        assert len(names) < len(tools.TOOL_FUNCS)


class TestSelectToolFuncs:
    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_weather_query_selects_weather_category(self):
        names = {fn.__name__ for fn in tools.select_tool_funcs("turbulence and winds near KJFK?")}
        assert "turbulence_forecast" in names and "weather_nearby" in names
        assert "decode_squawk" not in names

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_always_on_core_always_included(self):
        names = {fn.__name__ for fn in tools.select_tool_funcs("decode squawk 7500")}
        assert set(tools._ALWAYS_ON_TOOLS) <= names

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_unspecific_query_falls_back_to_full_set(self):
        # No category keyword hit → never prune (full recall).
        assert tools.select_tool_funcs("hello there") == list(tools.TOOL_FUNCS)

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_empty_query_returns_full_set(self):
        assert tools.select_tool_funcs("") == list(tools.TOOL_FUNCS)
        assert tools.select_tool_funcs(None) == list(tools.TOOL_FUNCS)

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=False)
    def test_disabled_returns_full_set(self):
        assert tools.select_tool_funcs("what's the METAR at KLAX?") == list(tools.TOOL_FUNCS)

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_adjacency_analytics_pulls_one_aircraft(self):
        # Pure analytics query (no aircraft-specific word) still carries the
        # one-aircraft tools via adjacency, for the drill-into-a-tail chain.
        names = {fn.__name__ for fn in tools.select_tool_funcs("what's the busiest this week?")}
        assert "platform_activity" in names  # analytics matched
        assert "aircraft_track" in names  # pulled by adjacency, not a query keyword

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True)
    def test_word_boundary_blocks_substring_false_positive(self):
        # "country" must NOT trip the analytics "count" keyword (naive substring bug).
        names = {fn.__name__ for fn in tools.select_tool_funcs("what aircraft by country?")}
        assert "lookup_airframe" in names  # one-aircraft matched via "aircraft"
        assert "platform_activity" not in names  # analytics NOT falsely pulled
        assert len(names) < len(tools.TOOL_FUNCS)

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=False)
    def test_would_route_names_ignores_enable_flag(self):
        # Shadow uses this to compute the hypothetical prune even when disabled.
        would = tools.would_route_names("what's the METAR at KLAX?")
        assert "airport_weather" in would and "my_alert_rules" not in would
        assert len(would) < len(tools.TOOL_FUNCS)


class TestRoutingShadow:
    @override_settings(ASSISTANT_TOOL_RETRIEVAL_SHADOW=True, ASSISTANT_TOOL_RETRIEVAL=True)
    def test_logs_missed_tools(self, caplog):
        import logging

        # A weather query would prune away my_alert_rules; if the agent called it,
        # shadow flags it as missed.
        with caplog.at_level(logging.INFO, logger="skyspy.services.assistant.agent"):
            agent._log_routing_shadow("what's the METAR at KLAX?", {"airport_weather", "my_alert_rules"})
        rec = [r.message for r in caplog.records if "routing_shadow" in r.message]
        assert rec and "my_alert_rules" in rec[0]

    @override_settings(ASSISTANT_TOOL_RETRIEVAL_SHADOW=False)
    def test_noop_when_shadow_disabled(self, caplog):
        import logging

        with caplog.at_level(logging.INFO, logger="skyspy.services.assistant.agent"):
            agent._log_routing_shadow("anything", {"airport_weather"})
        assert not [r for r in caplog.records if "routing_shadow" in r.message]


class TestCompactMode:
    @override_settings(FEEDER_LAT=47.9377, FEEDER_LON=-121.9687, ACARS_ENABLED=True, SAFETY_MONITORING_ENABLED=False)
    def test_station_context_grounds_time_and_location(self):
        ctx = json.loads(agent._station_context())
        # Receiver location the model would otherwise have to guess.
        assert ctx["receiver"] == {"lat": 47.9377, "lon": -121.9687}
        # A current-time frame of reference (LLM has no clock).
        assert ctx["utc_now"].endswith("Z") and ctx["units"].startswith("distance nm")
        # Only enabled subsystems are advertised.
        assert "acars" in ctx["features"] and "safety_monitoring" not in ctx["features"]

    @override_settings(FEEDER_LAT=1.0, FEEDER_LON=2.0, ASSISTANT_BRIEFING_ENABLED=False)
    def test_station_context_injected_even_when_briefing_disabled(self):
        # Station/time grounding is independent of the briefing toggle.
        composed = agent._compose_query("how many today?", None)
        assert "<station>" in composed and '"lat":1.0' in composed

    @override_settings(ASSISTANT_CONTEXT_WINDOW=0)
    def test_large_window_is_not_compact(self):
        assert agent.compact_mode() is False

    @override_settings(ASSISTANT_CONTEXT_WINDOW=8192)
    def test_small_window_is_compact(self):
        assert agent.compact_mode() is True

    @override_settings(ASSISTANT_CONTEXT_WINDOW=8192, ASSISTANT_MAX_RESULT_CHARS=6000)
    def test_compact_shrinks_result_cap(self):
        assert tools._max_result_chars() == tools._COMPACT_RESULT_CHARS

    @override_settings(ASSISTANT_CONTEXT_WINDOW=0, ASSISTANT_MAX_STEPS=15, ASSISTANT_MAX_STEPS_COMPACT=8)
    def test_large_window_uses_full_step_budget(self):
        assert agent._max_steps() == 15
        assert agent._recursion_limit() == 15 * 2 + 2

    @override_settings(ASSISTANT_CONTEXT_WINDOW=8192, ASSISTANT_MAX_STEPS=15, ASSISTANT_MAX_STEPS_COMPACT=8)
    def test_compact_caps_step_budget(self):
        assert agent._max_steps() == 8
        assert agent._recursion_limit() == 8 * 2 + 2

    @override_settings(ASSISTANT_CONTEXT_WINDOW=8192, ASSISTANT_MAX_HISTORY_MSGS=16, ASSISTANT_MAX_HISTORY_CHARS=3000)
    def test_compact_trims_history(self):
        history = [{"role": "user", "content": "x" * 5000} for _ in range(20)]
        out = agent._normalize_history(history)
        assert len(out) <= 4
        assert all(len(m["content"]) <= 800 for m in out)

    # ---------------------------------------------------------------------------
    # Agent helpers + gating
    # ---------------------------------------------------------------------------

    @staticmethod
    def _tool_msg(name, content, call_id="c1"):
        class ToolMessage:  # name-based detection in agent._tool_messages
            def __init__(self):
                self.name = name
                self.content = content
                self.tool_call_id = call_id
                self.tool_calls = []

        return ToolMessage()

    @staticmethod
    def _ai_msg(tool_calls):
        m = MagicMock()
        m.__class__.__name__ = "AIMessage"
        m.tool_calls = tool_calls
        return m

    def test_extract_sources_from_messages(self):
        messages = [
            self._ai_msg([{"id": "c1", "name": "lookup_airframe", "args": {"icao_hex": "A835AF"}}]),
            self._tool_msg("lookup_airframe", json.dumps({"icao_hex": "A835AF", "registration": "N628TS"}), "c1"),
            self._tool_msg("semantic_airframe_search", json.dumps({"results": [{"icao_hex": "ABC123"}]}), "c2"),
            self._tool_msg("platform_activity", json.dumps({"total": 5}), "c3"),  # no icao/reg -> ignored
        ]
        keys = {s["icao_hex"] for s in agent._extract_sources(messages)}
        assert "A835AF" in keys and "ABC123" in keys

    def test_summarize_steps(self):
        messages = [
            self._ai_msg([{"id": "c1", "name": "safety_summary", "args": {"hours": 24}}]),
            self._tool_msg("safety_summary", '{"total_events":3}', "c1"),
        ]
        summ = agent._summarize_steps(messages)
        assert summ[0]["tool"] == "safety_summary"
        assert summ[0]["args"] == {"hours": 24}

    @override_settings(ASSISTANT_ENABLED=False)
    def test_unavailable_when_disabled(self):
        assert agent.is_available() is False
        assert agent.ask("anything")["status"] == "unavailable"

    @override_settings(ASSISTANT_ENABLED=True, LLM_ENABLED=True, LLM_API_URL="http://vllm:8000/v1", LLM_API_KEY="")
    def test_available_for_local_endpoint_without_key(self):
        assert agent.is_available() is True

    @override_settings(
        ASSISTANT_ENABLED=True, LLM_ENABLED=True, LLM_API_URL="https://api.openai.com/v1", LLM_API_KEY=""
    )
    def test_unavailable_for_remote_without_key(self):
        assert agent.is_available() is False

    def test_empty_query(self):
        assert agent.ask("   ")["status"] == "empty_query"

    # -- recursion-limit graceful degradation (was: hard 503 error, tokens lost) --

    _LOCAL_LLM = {
        "ASSISTANT_ENABLED": True,
        "LLM_ENABLED": True,
        "LLM_API_URL": "http://vllm:8000/v1",
        "LLM_API_KEY": "",
    }

    def test_ask_recursion_limit_degrades_gracefully(self):
        from langgraph.errors import GraphRecursionError

        fake = MagicMock()
        # ask() iterates graph.stream() — raise from there (invoke is never
        # called; a plain MagicMock.stream silently iterates as empty, which
        # made this test assert the wrong path).
        fake.stream.side_effect = GraphRecursionError("Recursion limit of 22 reached")
        with override_settings(**self._LOCAL_LLM), patch.object(agent, "_build_agent", return_value=fake):
            result = agent.ask("keep chaining tools forever")
        # Not a hard error: a usable message with a distinct non-503 status.
        assert result["status"] == "incomplete"
        assert result["answer"]
        assert result.get("error") is None

    async def test_astream_recursion_limit_preserves_streamed_tokens(self):
        from langgraph.errors import GraphRecursionError

        async def _events(*args, **kwargs):
            chunk = MagicMock()
            chunk.content = "partial answer "
            yield {"event": "on_chat_model_stream", "data": {"chunk": chunk}}
            raise GraphRecursionError("Recursion limit of 22 reached")

        fake = MagicMock()
        fake.astream_events = _events
        with override_settings(**self._LOCAL_LLM), patch.object(agent, "_build_agent", return_value=fake):
            events = [e async for e in agent.astream("loop")]
        types = [e["type"] for e in events]
        # Streamed token survives, no error event, and we still finalize.
        assert "error" not in types
        assert types[-1] == "final"
        assert "partial answer" in events[-1]["answer"]


# ---------------------------------------------------------------------------
# Golden coverage — the toolset must cover the intents we expect to be asked
# ---------------------------------------------------------------------------


class TestGoldenCoverage:
    @pytest.mark.parametrize(
        "keyword,expected_tool",
        [
            ("military", "geographic_breakdown"),
            ("safety", "safety_summary"),
            ("trust", "semantic_airframe_search"),
            ("route", "lookup_route"),
            ("incident", "find_incidents"),
            ("acars", "acars_summary"),
            ("squawk", "decode_squawk"),
            ("airspace", "airspace_near"),
            ("VOR", "nearby_navaids"),
            ("callsign", "military_reference"),
            ("web", "web_search"),
            ("terrain", "elevation_at"),
            ("teletype", "decode_aviation_text"),
        ],
    )
    def test_intent_has_a_tool(self, keyword, expected_tool):
        by_name = {fn.__name__: (fn.__doc__ or "") for fn in tools.TOOL_FUNCS}
        assert expected_tool in by_name
        # The concept appears somewhere in the toolset's descriptions.
        assert any(keyword.lower() in doc.lower() for doc in by_name.values())


# ---------------------------------------------------------------------------
# Photo URLs the model hallucinates into the answer text are stripped — the
# real photo renders from the fetch_airframe_photo tool call, not the text.
# ---------------------------------------------------------------------------


class TestStripPhotoUrls:
    def test_strips_markdown_image(self):
        out = agent._strip_photo_urls("Photo:\n\n![A6-EDA](https://cdn.planespotters.net/x/a.jpg)\n\nAn A380.")
        assert "planespotters" not in out
        assert "!" not in out
        assert "An A380." in out

    def test_keeps_link_text_drops_image_target(self):
        out = agent._strip_photo_urls("See [this photo](https://airport-data.com/1234.jpg) of it.")
        assert out == "See this photo of it."

    def test_strips_bare_image_url(self):
        out = agent._strip_photo_urls("Photo: https://cdn.jetphotos.com/full/1_2.jpg by Jane.")
        assert "jetphotos" not in out
        assert "by Jane." in out

    def test_preserves_internal_anchor_links(self):
        text = "The A380 (hex [A6EDA](#A6EDA)) is on the [map](#map)."
        assert agent._strip_photo_urls(text) == text

    def test_empty_is_safe(self):
        assert agent._strip_photo_urls("") == ""
        assert agent._strip_photo_urls(None) is None


class TestPhotoIntent:
    @pytest.mark.parametrize(
        "query,expected",
        [
            ("show me a photo of N882SD", True),
            ("what does A6EDA look like", True),
            ("can I see a picture of ASA111", True),
            ("pull up an image of the A380", True),
            ("what is the busiest hour today", False),
            ("list military aircraft nearby", False),
            ("how many emergencies this week", False),
        ],
    )
    def test_wants_photo(self, query, expected):
        assert agent._wants_photo(query) is expected

    def test_photo_intent_injects_directive(self):
        composed = agent._compose_query("show me a photo of N882SD", None)
        assert "fetch_airframe_photo" in composed
        assert "User question:" in composed

    def test_no_directive_for_data_query(self):
        composed = agent._compose_query("how many emergencies this week", None)
        assert "fetch_airframe_photo" not in composed


class TestGroundRouteContext:
    """Ground aircraft → nearest airport, airborne → origin/dest from route_data."""

    def test_empty_list(self):
        assert agent._ground_route_context([]) == {}

    def test_grounded_aircraft_matched_to_airport(self, db):
        from skyspy.models.aviation import CachedAirport

        CachedAirport.objects.create(
            icao_id="KLAX", name="Los Angeles Intl", latitude=33.9416, longitude=-118.4085, airport_type="large"
        )
        with override_settings(FEEDER_LAT=33.94, FEEDER_LON=-118.40):
            ctx = agent._ground_route_context(
                [{"hex": "A1B2C3", "flight": "SWA100", "lat": 33.9416, "lon": -118.4085, "alt_baro": "ground"}]
            )
        assert ctx["on_ground"] == [{"cs": "SWA100", "at": "KLAX"}]

    def test_airborne_route_from_info(self, db):
        from skyspy.models.aircraft import AircraftInfo

        AircraftInfo.objects.create(
            icao_hex="DEAD01",
            route_callsign="UAL5",
            route_data={
                "callsign": "UAL5",
                "origin": {"icao": "KSFO"},
                "destination": {"icao": "KJFK"},
            },
        )
        ctx = agent._ground_route_context(
            [{"hex": "DEAD01", "flight": "UAL5", "lat": 34.0, "lon": -118.0, "alt_baro": 35000, "distance_nm": 12}]
        )
        assert ctx["departures"] == [{"cs": "UAL5", "from": "KSFO", "to": "KJFK"}]


# ---------------------------------------------------------------------------
# Routing contract — pruning must never drop a tool a plain query needs
# ---------------------------------------------------------------------------


def _routed(query: str) -> set[str]:
    return tools.would_route_names(query)


class TestRoutingKeepsNeededTools:
    """The system prompt's own worked examples and 'ALWAYS use this tool for…'
    phrasings must keep the tools they tell the model to call."""

    @pytest.mark.parametrize(
        ("query", "needed"),
        [
            # agent._EXAMPLES — worked examples 1-3.
            (
                "Is N425SC circling my neighborhood?",
                {"aircraft_track", "identify_law_enforcement", "airspace_near"},
            ),
            (
                "Anything unusual tonight?",
                {"platform_activity", "time_comparison", "find_safety_events", "detect_unusual_patterns"},
            ),
            (
                "What's that military plane overhead?",
                {"radar_filter", "identify_military", "military_reference"},
            ),
            # agent._MAPS_LINKS — the radar_filter asks.
            ("live view of law enforcement aircraft", {"radar_filter"}),
            ("show all GA aircraft", {"radar_filter"}),
            ("military traffic on the map", {"radar_filter"}),
            ("anything squawking emergency", {"radar_filter", "decode_squawk"}),
            ("show me widebodies", {"radar_filter"}),
            ("helicopters nearby", {"radar_filter"}),
            ("show 737s within 50nm", {"radar_filter"}),
            ("plot N882SD's track", {"plot_tracks"}),
            # agent._CORE_RULES — ownership questions go to semantic_airframe_search.
            ("which aircraft are owned by shell companies?", {"semantic_airframe_search"}),
            ("aircraft registered to a trust", {"semantic_airframe_search"}),
            # MORE TOOLS block.
            ("any TFRs near me?", {"nearby_advisories"}),
            ("any flight restrictions or advisories near me", {"nearby_advisories"}),
            ("is anything watching or following me?", {"threat_assessment"}),
            ("which plane flew the most today?", {"busiest_tails"}),
            ("what am I alerting on?", {"my_alert_rules"}),
            ("did my alerts fire?", {"my_alert_rules"}),
            ("what's on the watch list?", {"watched_aircraft"}),
            ("how high is that helicopter above the ground?", {"elevation_at"}),
        ],
    )
    def test_query_keeps_needed_tools(self, query, needed):
        assert needed <= _routed(query), f"{query!r} lost {sorted(needed - _routed(query))}"

    def test_possessive_my_alone_does_not_prune(self):
        # A bare "my" used to route to the 2-tool "user & station" category only.
        names = _routed("what is over my house?")
        assert names == {fn.__name__ for fn in tools.TOOL_FUNCS}

    def test_always_on_core_survives_every_route(self):
        for q in ("what's the METAR at KLAX?", "how do I use the REST API?", "did my alerts fire?"):
            assert set(tools._ALWAYS_ON_TOOLS) <= _routed(q)

    def test_scoped_query_is_still_pruned(self):
        # Routing must keep paying for itself on a clearly-scoped question.
        names = _routed("what's the METAR at KLAX?")
        assert "airport_weather" in names
        assert len(names) < len(tools.TOOL_FUNCS) // 2

    @override_settings(ASSISTANT_TOOL_RETRIEVAL=True, ASSISTANT_TOOL_RETRIEVAL_SHADOW=True)
    def test_shadow_mode_binds_full_toolset(self):
        captured = {}

        def _fake_get_tools(compact=False, query=None):
            captured["query"] = query
            return []

        with (
            patch("langchain_openai.ChatOpenAI", return_value=MagicMock()),
            patch("langchain.agents.create_agent", return_value=MagicMock()),
            patch.object(tools, "get_tools", side_effect=_fake_get_tools),
        ):
            agent._build_agent("what's the METAR at KLAX?")
        # No query reaches get_tools in shadow mode => the full registry is bound.
        assert captured["query"] is None


# ---------------------------------------------------------------------------
# Result truncation keeps the structure the app renders from
# ---------------------------------------------------------------------------


class TestStructuredTruncation:
    def _points(self, n):
        return [
            {
                "hex": f"A{i:05X}",
                "callsign": f"UAL{i}",
                "lat": 47.1234,
                "lon": -122.1234,
                "track": 123.4,
                "altitude": 35000,
                "type": "B738",
                "distance_nm": round(i * 1.1, 1),
                "military": False,
                "squawk": "1234",
            }
            for i in range(n)
        ]

    def test_oversized_list_result_stays_parseable_and_mappable(self):
        out = tools._json({"count": 60, "military_only": False, "aircraft": self._points(60)})
        assert len(out) <= tools._max_result_chars()
        data = json.loads(out)
        assert data["_truncated"] is True and data["_omitted"]["aircraft"] > 0
        # Closest-first rows survive, and the map still renders from the observation.
        assert data["aircraft"][0]["hex"] == "A00000"
        rendered = agent._map_from_obs("live_aircraft_map", out)
        assert rendered and len(rendered["points"]) == len(data["aircraft"])

    def test_small_result_is_untouched(self):
        payload = {"count": 2, "aircraft": self._points(2)}
        assert json.loads(tools._json(payload)) == payload

    def test_radar_command_survives_truncation(self):
        out = tools._json(
            {
                "label": "GA",
                "count": 300,
                "aircraft": self._points(120),
                "radar": {"label": "GA", "match": {"ga": True}, "view": "fit"},
            }
        )
        cmd = agent._radar_from_obs(out)
        assert cmd and cmd["match"] == {"ga": True}

    def test_decimate_keeps_both_ends(self):
        seq = list(range(10))
        out = tools._decimate(seq)
        assert out[0] == 0 and out[-1] == 9 and len(out) < len(seq)

    def test_long_track_still_renders_a_polyline(self):
        from datetime import UTC, datetime, timedelta

        base = datetime(2026, 1, 1, tzinfo=UTC)
        rows = [
            {
                "latitude": 47.0 + i * 0.001,
                "longitude": -122.0 - i * 0.001,
                "altitude_baro": 12000,
                "track": 123.4,
                "vertical_rate": -640,
                "timestamp": base + timedelta(seconds=10 * i),
            }
            for i in range(200)
        ]
        with (
            patch.object(tools, "_resolve_to_hex", return_value="ABC123"),
            patch.object(tools, "_query_track_rows", return_value=(len(rows), rows)),
        ):
            out = tools.aircraft_track("ABC123", points=200)
        assert len(out) <= tools._max_result_chars()
        data = json.loads(out)
        assert data["downsampled"] is True
        # Thinned evenly, not tail-chopped: first and last fixes are both kept.
        assert data["track"][0]["lat"] == rows[0]["latitude"]
        assert data["track"][-1]["lat"] == rows[-1]["latitude"]
        rendered = agent._map_from_obs("aircraft_track", out)
        assert rendered and rendered["polyline"] is True

    @override_settings(ASSISTANT_CONTEXT_WINDOW=0, ASSISTANT_CONTEXT_WINDOW_AUTO=True, ASSISTANT_MAX_RESULT_CHARS=6000)
    def test_auto_detected_small_window_shrinks_result_cap(self):
        from django.core.cache import cache

        cache.set(tools.CTX_DETECT_CACHE_KEY, 8192, 60)
        assert tools._max_result_chars() == tools._COMPACT_RESULT_CHARS
        cache.set(tools.CTX_DETECT_CACHE_KEY, 131072, 60)
        assert tools._max_result_chars() == 6000


class TestToolFixes:
    def test_six_char_callsign_is_not_treated_as_hex(self, db):
        from django.utils import timezone

        from skyspy.models import AircraftSighting

        AircraftSighting.objects.create(
            timestamp=timezone.now(), icao_hex="A1B2C3", callsign="UAL123", latitude=47.0, longitude=-122.0
        )
        by_callsign = json.loads(tools.find_sightings("UAL123"))
        assert by_callsign["count"] >= 1
        by_hex = json.loads(tools.find_sightings("a1b2c3"))
        assert by_hex["count"] >= 1

    def test_photo_tool_failure_becomes_error_json(self):
        with patch.object(tools, "_resolve_to_hex", side_effect=RuntimeError("db down")):
            data = json.loads(tools.fetch_airframe_photo("N882SD"))
        assert "error" in data and data["tool"] == "fetch_airframe_photo"


# ---------------------------------------------------------------------------
# Context-window probe caching
# ---------------------------------------------------------------------------


class TestContextWindowProbe:
    _AUTO = {
        "ASSISTANT_CONTEXT_WINDOW": 0,
        "ASSISTANT_CONTEXT_WINDOW_AUTO": True,
        "LLM_API_URL": "http://vllm:8000/v1",
        "LLM_MODEL": "served-model",
        "ASSISTANT_MODEL": "",
    }

    @staticmethod
    def _spy_cache_set():
        from django.core.cache import caches

        backend = caches["default"]
        return patch.object(backend, "set", wraps=backend.set)

    def test_failed_probe_is_only_cached_briefly(self):
        with (
            override_settings(**self._AUTO),
            patch("skyspy.services.http_client.get_json", return_value=None),
            self._spy_cache_set() as cache_set,
        ):
            assert agent._detect_context_window() == 0
        key, value, ttl = cache_set.call_args.args
        assert key == tools.CTX_DETECT_CACHE_KEY
        assert value == 0 and ttl == agent._CTX_DETECT_MISS_TTL

    def test_successful_probe_is_cached_long(self):
        payload = {"data": [{"id": "served-model", "max_model_len": 8192}]}
        with (
            override_settings(**self._AUTO),
            patch("skyspy.services.http_client.get_json", return_value=payload),
            self._spy_cache_set() as cache_set,
        ):
            assert agent._detect_context_window() == 8192
        assert cache_set.call_args.args[2] == agent._CTX_DETECT_TTL

    def test_single_unnamed_model_is_used(self):
        payload = {"data": [{"id": "something-else", "max_model_len": 8192}]}
        with (
            override_settings(**self._AUTO),
            patch("skyspy.services.http_client.get_json", return_value=payload),
        ):
            assert agent._detect_context_window() == 8192

    def test_unmatched_model_among_many_is_not_guessed(self):
        payload = {"data": [{"id": "tiny", "max_model_len": 4096}, {"id": "big", "max_model_len": 131072}]}
        with (
            override_settings(**self._AUTO),
            patch("skyspy.services.http_client.get_json", return_value=payload),
        ):
            assert agent._detect_context_window() == 0


# ---------------------------------------------------------------------------
# Run deadline (ASSISTANT_TIMEOUT bounds the whole run) + partial-result fields
# ---------------------------------------------------------------------------


def _ai(content="", tool_calls=None):
    from langchain_core.messages import AIMessage

    return AIMessage(content=content, tool_calls=tool_calls or [])


def _tool_msg(content, name, call_id="call_1"):
    from langchain_core.messages import ToolMessage

    return ToolMessage(content=content, name=name, tool_call_id=call_id)


class TestRunDeadline:
    _LOCAL_LLM = {
        "ASSISTANT_ENABLED": True,
        "LLM_ENABLED": True,
        "LLM_API_URL": "http://vllm:8000/v1",
        "LLM_API_KEY": "",
    }

    def _partial_state(self):
        call = {"id": "call_1", "name": "lookup_airframe", "args": {"identifier": "N1"}, "type": "tool_call"}
        return {
            "messages": [
                _ai(tool_calls=[call]),
                _tool_msg('{"icao_hex":"ABC123","registration":"N1"}', "lookup_airframe"),
            ]
        }

    def test_ask_deadline_finishes_through_synthesis(self):
        state = self._partial_state()

        def _stream(*args, **kwargs):
            while True:  # never settles — only the deadline can end this run
                yield state

        fake = MagicMock()
        fake.stream.side_effect = _stream
        with (
            override_settings(**self._LOCAL_LLM, ASSISTANT_TIMEOUT=60),
            patch.object(agent, "_build_agent", return_value=fake),
            patch.object(agent, "_run_deadline", return_value=0.0),  # already expired
            patch.object(agent, "_force_final_answer", return_value="Synthesized from data.") as synth,
        ):
            result = agent.ask("keep going")
        assert result["status"] == "ok"
        assert result["answer"] == "Synthesized from data."
        # The gathered tool data fed the synthesis, on a short capped timeout.
        assert synth.call_args.args[3] == ['{"icao_hex":"ABC123","registration":"N1"}']
        assert 0 < synth.call_args.kwargs["timeout"] <= agent._TIMEOUT_SYNTHESIS_CAP_S
        # Work already done is not thrown away.
        assert result["steps"][0]["tool"] == "lookup_airframe"
        assert result["sources"] == [{"icao_hex": "ABC123", "registration": "N1"}]

    def test_ask_deadline_without_synthesis_reports_incomplete(self):
        state = self._partial_state()
        fake = MagicMock()
        fake.stream.side_effect = lambda *a, **k: iter([state, state])
        with (
            override_settings(**self._LOCAL_LLM),
            patch.object(agent, "_build_agent", return_value=fake),
            patch.object(agent, "_run_deadline", return_value=0.0),
            patch.object(agent, "_force_final_answer", return_value=""),
        ):
            result = agent.ask("keep going")
        assert result["status"] == "incomplete"
        assert "time" in result["answer"]
        assert result.get("error") is None

    def test_ask_finished_answer_is_kept_even_past_deadline(self):
        fake = MagicMock()
        fake.stream.side_effect = lambda *a, **k: iter([{"messages": [_ai("All quiet.")]}])
        with (
            override_settings(**self._LOCAL_LLM),
            patch.object(agent, "_build_agent", return_value=fake),
            patch.object(agent, "_run_deadline", return_value=0.0),
            patch.object(agent, "_force_final_answer") as synth,
        ):
            result = agent.ask("anything?")
        assert result["status"] == "ok" and result["answer"] == "All quiet."
        synth.assert_not_called()

    def test_ask_recursion_limit_keeps_gathered_renders(self):
        from langgraph.errors import GraphRecursionError

        call = {"id": "call_1", "name": "fetch_airframe_photo", "args": {"aircraft": "N1"}, "type": "tool_call"}
        state = {
            "messages": [
                _ai(tool_calls=[call]),
                _tool_msg('{"icao_hex":"ABC123","registration":"N1"}', "fetch_airframe_photo"),
            ]
        }

        def _stream(*args, **kwargs):
            yield state
            raise GraphRecursionError("Recursion limit reached")

        fake = MagicMock()
        fake.stream.side_effect = _stream
        with (
            override_settings(**self._LOCAL_LLM),
            patch.object(agent, "_build_agent", return_value=fake),
            patch.object(agent, "_force_final_answer", return_value="Here it is."),
        ):
            result = agent.ask("show me N1")
        assert result["status"] == "ok"
        assert result["photos"] and result["photos"][0]["src"].endswith("/ABC123")
        assert result["steps"][0]["tool"] == "fetch_airframe_photo"

    async def test_astream_deadline_ends_with_final_not_error(self):
        import asyncio

        async def _events(*args, **kwargs):
            yield {"event": "on_tool_start", "name": "lookup_airframe", "data": {"input": {}}}
            yield {
                "event": "on_tool_end",
                "name": "lookup_airframe",
                "data": {"output": '{"icao_hex":"ABC123","registration":"N1"}'},
            }
            await asyncio.sleep(30)  # a hung model call — only the deadline ends it
            yield {"event": "never"}

        fake = MagicMock()
        fake.astream_events = _events
        with (
            override_settings(**self._LOCAL_LLM, ASSISTANT_TIMEOUT=2),
            patch.object(agent, "_build_agent", return_value=fake),
            patch.object(agent, "_force_final_answer", return_value="Best effort answer.") as synth,
        ):
            events = [e async for e in agent.astream("hang")]
        types = [e["type"] for e in events]
        assert "error" not in types and types[-1] == "final"
        assert events[-1]["answer"] == "Best effort answer."
        assert events[-1]["sources"] == [{"icao_hex": "ABC123", "registration": "N1"}]
        assert synth.call_args.args[3] == ['{"icao_hex":"ABC123","registration":"N1"}']

    @override_settings(ASSISTANT_TIMEOUT=0)
    def test_no_deadline_when_timeout_unset(self):
        assert agent._run_deadline() is None

    def test_force_final_puts_system_first_and_one_user_turn(self):
        captured = {}

        class _LLM:
            def invoke(self, messages):
                captured["messages"] = messages
                return MagicMock(content="ok")

        history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "reply"}]
        with patch("langchain_openai.ChatOpenAI", return_value=_LLM()):
            assert agent._force_final_answer("the question", None, history, ["tool data"]) == "ok"
        roles = [m["role"] for m in captured["messages"]]
        assert roles == ["system", "user", "assistant", "user"]
        last = captured["messages"][-1]["content"]
        assert "the question" in last and "Data gathered so far" in last and "tool data" in last
