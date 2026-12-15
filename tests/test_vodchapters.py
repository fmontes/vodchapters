import json
import runpy
from pathlib import Path

import pytest

from vodchapters import chapters, cli, pipeline, settings, transcripts, youtube
from vodchapters.state import State


def test_transcripts_directory_default_and_override(tmp_path, monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda path: False)
    monkeypatch.delenv("VODCHAPTERS_TRANSCRIPTS", raising=False)
    monkeypatch.setenv("CHAPTERS_DATA_DIR", str(tmp_path / "data"))

    defaults = runpy.run_path(settings.__file__)
    shared = Path("~/Developer/business/ocorres/clips/transcripts").expanduser().resolve()
    assert defaults["TRANSCRIPTS_DIR"] == shared
    assert defaults["RESTREAM_TRANSCRIPTS_DIR"] == shared / "restream"

    override = tmp_path / "transcripts"
    monkeypatch.setenv("VODCHAPTERS_TRANSCRIPTS", str(override))
    configured = runpy.run_path(settings.__file__)
    assert configured["TRANSCRIPTS_DIR"] == override
    assert configured["RESTREAM_TRANSCRIPTS_DIR"] == override / "restream"

    override.mkdir()
    configured["prepare_dirs"]()
    assert (override / "restream").is_dir()
    assert (tmp_path / "data" / "chapters").is_dir()
    assert (tmp_path / "data" / "tmp").is_dir()


def test_format_time():
    assert chapters.format_time(0) == "00:00"
    assert chapters.format_time(284) == "04:44"
    assert chapters.format_time(3661) == "1:01:01"


def test_replace_preserves_description_and_replaces_owned_block():
    first = chapters.replace_chapter_block("Original links", chapters.chapter_block([
        {"start_seconds": 0, "title": "Intro"},
        {"start_seconds": 60, "title": "Topic"},
        {"start_seconds": 120, "title": "Closing"},
    ]))
    second = chapters.replace_chapter_block(first, chapters.chapter_block([
        {"start_seconds": 0, "title": "Opening"},
        {"start_seconds": 70, "title": "Main idea"},
        {"start_seconds": 140, "title": "Wrap-up"},
    ]))
    assert second.startswith("Original links\n\n")
    assert second.count("CHAPTERS") == 1
    assert "00:00 Opening" in second
    assert "00:00 Intro" not in second


def test_validate_chapters():
    valid = [{"start_seconds": 0, "title": "A"}, {"start_seconds": 20, "title": "B"}, {"start_seconds": 40, "title": "C"}]
    assert chapters.validate_chapters(valid, 55) == valid
    with pytest.raises(ValueError, match="first chapter"):
        chapters.validate_chapters([{**valid[0], "start_seconds": 1}, *valid[1:]], 55)
    with pytest.raises(ValueError, match="at least 10"):
        chapters.validate_chapters(valid, 45)


def test_normalize_macwhisper_shapes():
    payload = {"segments": [{"startTime": 0, "endTime": 2.5, "text": " hello "}]}
    assert transcripts.normalize_transcript(payload) == [{"start": 0.0, "end": 2.5, "text": "hello"}]
    # MacWhisper exports milliseconds; transcribe() passes scale=0.001.
    assert transcripts.normalize_transcript([{"start": 1, "end": 3920, "text": "ms"}], scale=0.001) == [
        {"start": 0.001, "end": 3.92, "text": "ms"}]


def test_normalize_restream_transcript():
    transcript = "00:00:02 [Speaker 1]\nBuenas tardes.\n\n00:00:04 [Speaker 2]\nOk.\n"
    assert transcripts.normalize_restream_transcript(transcript) == [
        {"start": 2.0, "end": 4.0, "text": "[Speaker 1] Buenas tardes."},
        {"start": 4.0, "end": 14.0, "text": "[Speaker 2] Ok."},
    ]


def test_state_persists_each_episode(tmp_path: Path):
    state = State(tmp_path / "state.db")
    video = settings.Video("abc", "Title", 1, "url")
    state.upsert_video(video)
    state.commit_discovery()
    state.save("abc", "completed", "completed")
    state.close()
    reopened = State(tmp_path / "state.db")
    assert reopened.status("abc") == "completed"
    reopened.close()


def test_prompt_template_has_required_placeholders():
    prompt = (settings.ROOT / "CHAPTER_PROMPT.md").read_text()
    assert "{{TRANSCRIPT_PATH}}" in prompt
    assert "{{EPISODE_TITLE}}" in prompt


def test_dead_token_fails_fast_without_browser(tmp_path: Path):
    from vodchapters.auth import AuthRequired, load_credentials

    with pytest.raises(AuthRequired):
        load_credentials(tmp_path / "token.json", tmp_path / "secret.json", ["scope"])


def test_publish_run_exits_3_when_reauth_needed(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", [
        "vodchapters", "--video", "abc", "--token", str(tmp_path / "token.json"),
        "--client-secret", str(tmp_path / "secret.json"),
    ])
    assert cli.main() == settings.EXIT_REAUTH
    assert f"{settings.COMMAND} --auth" in capsys.readouterr().err


def test_json_report_is_the_only_stdout(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", [
        "vodchapters", "--json", "--video", "abc", "--token", str(tmp_path / "token.json"),
        "--client-secret", str(tmp_path / "secret.json"),
    ])
    assert cli.main() == settings.EXIT_REAUTH
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["exit_code"] == settings.EXIT_REAUTH
    assert "--auth" in report["next_action"] and report["episodes"] == []


def test_json_dry_run_reuses_cached_chapters(tmp_path: Path, monkeypatch, capsys):
    for name in ("TRANSCRIPTS_DIR", "RESTREAM_TRANSCRIPTS_DIR", "CHAPTERS_DIR", "TEMP_DIR"):
        monkeypatch.setattr(settings, name, tmp_path / name.lower())
    monkeypatch.setattr(settings, "STATE_DB", tmp_path / "state.sqlite3")
    settings.prepare_dirs()
    (settings.TRANSCRIPTS_DIR / "abc.json").write_text(json.dumps(
        [{"start": 0.0, "end": 600.0, "text": "hola"}]))
    chapters.write_chapters(settings.CHAPTERS_DIR / "abc.json",
                            [{"start_seconds": s, "title": f"t{s}"} for s in (0, 100, 200)])
    monkeypatch.setattr("sys.argv", ["vodchapters", "--json", "--dry-run", "--video", "abc"])
    assert cli.main() == settings.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["ready"] == 1 and report["completed"] == 0
    assert report["episodes"][0]["status"] == "ready"
    assert report["episodes"][0]["transcript_source"] == "cached"


def test_shift_drops_trimmed_chapters_and_keeps_the_one_playing_at_zero():
    original = [{"start_seconds": s, "title": f"t{s}"} for s in (0, 200, 400, 900)]
    shifted = chapters.shift_chapters(original, -309, 1000)
    assert shifted == [{"start_seconds": 0, "title": "t200"}, {"start_seconds": 91, "title": "t400"},
                       {"start_seconds": 591, "title": "t900"}]
    with pytest.raises(ValueError):
        chapters.shift_chapters(original, -895, 105)  # Only two chapters would remain.


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch):
    for name in ("TRANSCRIPTS_DIR", "RESTREAM_TRANSCRIPTS_DIR", "CHAPTERS_DIR", "TEMP_DIR"):
        monkeypatch.setattr(settings, name, tmp_path / name.lower())
    monkeypatch.setattr(settings, "STATE_DB", tmp_path / "state.sqlite3")
    settings.prepare_dirs()
    (settings.TRANSCRIPTS_DIR / "abc.json").write_text(json.dumps(
        [{"start": 0.0, "end": 1000.0, "text": "hola"}]))
    chapters.write_chapters(settings.CHAPTERS_DIR / "abc.json",
                            [{"start_seconds": s, "title": f"t{s}"} for s in (0, 200, 400, 900)])
    state = State(settings.STATE_DB)
    state.upsert_video(settings.Video("abc", "Real title", 5, "https://youtu.be/abc"))
    state.save("abc", "completed", "completed")
    state.close()
    return tmp_path


def run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr("sys.argv", ["vodchapters", *argv])
    code = cli.main()
    return code, json.loads(capsys.readouterr().out)


def test_status_lists_only_unfinished_by_default(sandbox, monkeypatch, capsys):
    code, report = run_cli(monkeypatch, capsys, "status", "--json")
    assert code == 0 and report == {"counts": {"completed": 1}, "episodes": []}
    code, report = run_cli(monkeypatch, capsys, "status", "--json", "--video", "abc")
    assert report["episodes"][0]["title"] == "Real title" and report["episodes"][0]["has_chapters"]


def test_completed_episode_needs_force_and_keeps_its_title(sandbox, monkeypatch, capsys):
    code, report = run_cli(monkeypatch, capsys, "--json", "--dry-run", "--video", "abc")
    assert code == 0 and report["episodes"] == []
    code, report = run_cli(monkeypatch, capsys, "--json", "--dry-run", "--video", "abc", "--force")
    assert report["episodes"][0]["title"] == "Real title"
    assert report["episodes"][0]["status"] == "ready"


def test_shift_command_rewrites_file_and_reopens_episode(sandbox, monkeypatch, capsys):
    code, report = run_cli(monkeypatch, capsys, "shift", "abc", "--seconds", "-309", "--json")
    assert code == 0 and report["dropped"] == 1
    saved, shift = chapters.read_chapters(settings.CHAPTERS_DIR / "abc.json")
    assert saved[1]["start_seconds"] == 91 and shift == -309  # The file carries its own offset.
    code, report = run_cli(monkeypatch, capsys, "status", "--json")
    assert report["episodes"][0]["status"] == "pending"


def test_partial_downloads_are_not_treated_as_audio(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TEMP_DIR", tmp_path)
    (tmp_path / "abc.m4a.part").write_bytes(b"x")
    (tmp_path / "abc.m4a.ytdl").write_bytes(b"x")
    assert youtube.existing_audio("abc") is None
    (tmp_path / "abc.m4a").write_bytes(b"x")
    assert youtube.existing_audio("abc") == tmp_path / "abc.m4a"


def test_parse_iso_duration():
    assert youtube.parse_iso_duration("PT1H5M28S") == 3928
    assert youtube.parse_iso_duration("PT45S") == 45
    assert youtube.parse_iso_duration("") == 0


class FakeYouTube:
    duration = 1000
    updates: list = []

    def __init__(self, *args, **kwargs):
        pass

    def metadata(self, video_ids):
        return {v: {"snippet": {"title": "Real title", "description": "Intro"},
                    "duration": self.duration} for v in video_ids}

    def update_description(self, video_id, snippet, description):
        FakeYouTube.updates.append((video_id, description))


def test_trimmed_upload_is_refused_until_chapters_are_shifted(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(cli, "YouTubeClient", FakeYouTube)
    monkeypatch.setattr(FakeYouTube, "duration", 691)  # 309 s shorter than the 1000 s transcript.
    monkeypatch.setattr(FakeYouTube, "updates", [])
    code, report = run_cli(monkeypatch, capsys, "--json", "--video", "abc", "--force")
    assert code == settings.EXIT_FAILED and FakeYouTube.updates == []
    assert f"{settings.COMMAND} shift abc --seconds -CUT" in report["episodes"][0]["next_action"]
    assert "309s shorter" in report["episodes"][0]["error"]
    _, stored = run_cli(monkeypatch, capsys, "status", "--json", "--video", "abc")
    assert (stored["episodes"][0]["status"], stored["episodes"][0]["stage"]) == ("failed", "publish")

    run_cli(monkeypatch, capsys, "shift", "abc", "--seconds", "-309", "--json")
    code, report = run_cli(monkeypatch, capsys, "--json", "--video", "abc")
    assert code == settings.EXIT_OK and report["episodes"][0]["description_updated"]
    assert "00:00 t200\n01:31 t400\n09:51 t900" in FakeYouTube.updates[0][1]


def test_end_trim_can_be_published_with_skip_flag(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(cli, "YouTubeClient", FakeYouTube)
    monkeypatch.setattr(FakeYouTube, "duration", 930)
    monkeypatch.setattr(FakeYouTube, "updates", [])
    code, _ = run_cli(monkeypatch, capsys, "--json", "--video", "abc", "--force")
    assert code == settings.EXIT_FAILED
    code, _ = run_cli(monkeypatch, capsys, "--json", "--video", "abc", "--retry-failed", "--skip-trim-check")
    assert code == settings.EXIT_OK and len(FakeYouTube.updates) == 1


def test_transcriber_setting_picks_the_engine(tmp_path: Path, monkeypatch):
    import sys
    import types

    calls = {}

    def fake_transcribe(path, path_or_hf_repo, language):
        calls.update(path=path, model=path_or_hf_repo, language=language)
        return {"segments": [{"start": 0.0, "end": 2.5, "text": " hola "}]}

    monkeypatch.setitem(sys.modules, "mlx_whisper", types.SimpleNamespace(transcribe=fake_transcribe))
    monkeypatch.setenv("TRANSCRIBER", "mlx")
    monkeypatch.delenv("TRANSCRIBER_MODEL", raising=False)
    monkeypatch.setenv("MW_MODEL", "macwhisper-only-id")  # Must not reach another engine.
    output = tmp_path / "abc.json"
    transcripts.transcribe(tmp_path / "abc.m4a", output, None, "auto")
    assert json.loads(output.read_text()) == [{"start": 0.0, "end": 2.5, "text": "hola"}]
    assert calls["model"] == transcripts.DEFAULT_MLX_MODEL and calls["language"] is None

    monkeypatch.setenv("TRANSCRIBER", "nope")
    with pytest.raises(RuntimeError, match="TRANSCRIBER must be one of"):
        transcripts.transcribe(tmp_path / "abc.m4a", output, None, "auto")


def test_rejected_grant_during_publish_exits_reauth_not_blocked(sandbox, monkeypatch, capsys):
    class Rejecting(FakeYouTube):
        def update_description(self, video_id, snippet, description):
            raise youtube.classify_api_error(Exception("HttpError 401 Invalid Credentials"))

    monkeypatch.setattr(cli, "YouTubeClient", Rejecting)
    code, report = run_cli(monkeypatch, capsys, "--json", "--video", "abc", "--force")
    assert code == settings.EXIT_REAUTH and "--auth" in report["next_action"]
    assert report["episodes"][0]["status"] == "blocked"
    assert isinstance(youtube.classify_api_error(Exception("quotaExceeded")), settings.ApiUnavailable)


def test_unknown_video_fails_before_any_download(sandbox, monkeypatch, capsys):
    class Empty(FakeYouTube):
        def metadata(self, video_ids):
            return {}

    monkeypatch.setattr(cli, "YouTubeClient", Empty)
    monkeypatch.setattr(pipeline, "download_audio", lambda *a, **k: pytest.fail("must not download"))
    code, report = run_cli(monkeypatch, capsys, "--json", "--video", "nope")
    assert code == settings.EXIT_FAILED and "no video with this ID" in report["episodes"][0]["error"]


@pytest.mark.parametrize("argv", [["--video", "../x"], ["--video", "*"], ["shift", "a/b", "--seconds", "1"],
                                  ["status", "--video", "a b"]])
def test_video_ids_that_could_escape_the_data_folder_are_rejected(argv, monkeypatch):
    monkeypatch.setattr("sys.argv", ["vodchapters", *argv])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2


def test_in_progress_restream_transcription_waits_instead_of_downloading(sandbox, monkeypatch, capsys):
    def pending(video, output, wait_for_pending=True):
        if wait_for_pending:
            raise settings.TranscriptPending("Restream is still transcribing event e1")
        return "Restream event e1 transcription is InProgress"

    (settings.TRANSCRIPTS_DIR / "abc.json").unlink()
    monkeypatch.setattr(pipeline, "restream_transcript", pending)
    monkeypatch.setattr(pipeline, "download_audio", lambda *a, **k: pytest.fail("must not download while waiting"))
    code, report = run_cli(monkeypatch, capsys, "--json", "--dry-run", "--video", "abc", "--force")
    assert code == settings.EXIT_BLOCKED and report["waiting"] == 1
    assert report["episodes"][0]["status"] == "waiting"
    assert "--audio-fallback" in report["episodes"][0]["next_action"]
    code, report = run_cli(monkeypatch, capsys, "status", "--json", "--video", "abc")
    assert report["episodes"][0]["status"] == "completed"  # Waiting never changes stored state.


def test_dry_run_does_not_reopen_a_published_episode(sandbox, monkeypatch, capsys):
    run_cli(monkeypatch, capsys, "--json", "--dry-run", "--video", "abc", "--force")
    code, report = run_cli(monkeypatch, capsys, "status", "--json", "--video", "abc")
    assert report["episodes"][0]["status"] == "completed"


def test_status_does_not_modify_the_database(sandbox, monkeypatch, capsys):
    before = settings.STATE_DB.read_bytes()
    settings.STATE_DB.chmod(0o444)
    code, _ = run_cli(monkeypatch, capsys, "status", "--json", "--all")
    assert code == settings.EXIT_OK and settings.STATE_DB.read_bytes() == before


def test_auth_command_reports_a_grant_that_cannot_edit_the_channel(tmp_path, monkeypatch, capsys):
    class Granted(FakeYouTube):
        def ownership_problem(self, channel_id):
            return f"This grant does not own channel {channel_id}."

    monkeypatch.setattr(cli, "YouTubeClient", Granted)
    monkeypatch.setenv("YOUTUBE_CHANNEL_ID", "UCx")
    monkeypatch.setattr("sys.argv", ["vodchapters", "--auth", "--token", str(tmp_path / "t.json")])
    assert cli.main() == 1
    assert "does not own channel UCx" in capsys.readouterr().err


def test_restream_requests_must_be_https():
    from vodchapters import restream
    with pytest.raises(RuntimeError, match="non-HTTPS"):
        restream.request("file:///etc/hosts")


def test_only_outcomes_are_stored_and_legacy_chapter_lists_are_rejected(tmp_path: Path):
    state = State(tmp_path / "state.db")
    state.upsert_video(settings.Video("abc", "Title", 1, "url"))
    with pytest.raises(ValueError, match="unknown status"):
        state.save("abc", "transcribed", "transcript")
    state.close()
    legacy = tmp_path / "abc.json"
    legacy.write_text(json.dumps([{"start_seconds": 0, "title": "t"}]))
    with pytest.raises(ValueError, match="not a chapters file"):
        chapters.read_chapters(legacy)


def test_pipeline_runs_without_the_command_line(sandbox, monkeypatch):
    state = State(settings.STATE_DB)
    outcome = pipeline.run(pipeline.Options(video_id="abc", force=True), state, FakeYouTube())
    state.close()
    assert [e.status for e in outcome.episodes] == ["completed"] and outcome.stopped is None
