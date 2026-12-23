"""
Unit tests pro Language Overlay Tool

Testuje kritické funkce: parsování konfigurace, detekci jazyků,
logiku hledání a error handling.

Spuštění:
    pytest test_language.py -v
    pytest test_language.py -v --cov=language_refactored
"""

import pytest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open
import yaml

# Importujeme testované moduly
import sys
sys.path.insert(0, str(Path(__file__).parent))

try:
    from language_refactored import (
        load_config,
        get_languages_from_video,
        get_languages_from_override,
        find_first_video,
        find_poster,
        ConfigurationError,
        ToolNotFoundError,
    )
except ImportError as e:
    pytest.skip(f"Nelze importovat modul: {e}", allow_module_level=True)


# ============================================================================
# FIXTURES
# ============================================================================

@pytest.fixture
def temp_config():
    """Vytvoří dočasný config soubor."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
        config = {
            "directories": ["/movies", "/tv"],
            "overlay_dir": "/overlays",
            "visualization": {
                "flag_width_percent": 20,
                "bottom_margin_percent": 2,
                "left_margin_percent": 2,
                "spacing_percent": 10
            },
            "files": {
                "poster_names": ["folder.jpg", "folder.png"],
                "video_extensions": [".mkv", ".mp4"],
                "max_depth": 3
            },
            "processing": {
                "max_workers": 8
            },
            "metadata": {
                "marker_value": "993"
            },
            "permissions": {
                "mode": 0o644,
                "owner": "nobody"
            },
            "logging": {
                "level": "INFO"
            }
        }
        yaml.dump(config, f)
        return Path(f.name)


@pytest.fixture
def temp_dir():
    """Vytvoří dočasný adresář pro testy."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def mock_logger():
    """Mock logger instance."""
    logger = MagicMock()
    return logger


# ============================================================================
# TESTY - KONFIGURACE
# ============================================================================

class TestConfiguration:
    """Testy pro načítání a validaci konfigurace."""
    
    def test_load_valid_config(self, temp_config):
        """Test načtení validního config souboru."""
        config = load_config(temp_config)
        
        assert config is not None
        assert "directories" in config
        assert "overlay_dir" in config
        assert config["visualization"]["flag_width_percent"] == 20
    
    def test_load_nonexistent_config(self):
        """Test chyby při nenalezeném config souboru."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config(Path("/nonexistent/config.yaml"))
        
        assert "does not exist" in str(exc_info.value)
    
    def test_load_invalid_yaml(self, temp_dir):
        """Test chyby při neplatném YAML syntaxu."""
        config_file = temp_dir / "invalid.yaml"
        config_file.write_text("invalid: yaml: syntax: [")
        
        with pytest.raises(ConfigurationError) as exc_info:
            load_config(config_file)
        
        assert "YAML" in str(exc_info.value)
    
    def test_load_missing_required_key(self, temp_dir):
        """Test chyby když chybí povinný klíč."""
        config_file = temp_dir / "incomplete.yaml"
        config_file.write_text("overlay_dir: /overlays\n")
        
        with pytest.raises(ConfigurationError) as exc_info:
            load_config(config_file)
        
        assert "directories" in str(exc_info.value) or "Required key" in str(exc_info.value)


# ============================================================================
# TESTY - DETEKCE JAZYKŮ
# ============================================================================

class TestLanguageDetection:
    """Testy pro detekci jazyků."""
    
    def test_get_languages_from_override_exists(self, temp_dir, mock_logger):
        """Test čtení jazyků z override souboru."""
        # Vytvoř override soubor
        override_file = temp_dir / "language.cs.en.de"
        override_file.touch()
        
        langs = get_languages_from_override(temp_dir, mock_logger)
        
        assert langs == ["cs", "en", "de"]
        mock_logger.debug.assert_called()
    
    def test_get_languages_from_override_not_exists(self, temp_dir, mock_logger):
        """Test když neexistuje override soubor."""
        langs = get_languages_from_override(temp_dir, mock_logger)
        
        assert langs is None
    
    @patch('subprocess.run')
    def test_get_languages_from_video_success(self, mock_run, mock_logger):
        """Test úspěšné čtení jazyků z videa."""
        ffprobe_output = {
            "streams": [
                {"tags": {"language": "eng"}},
                {"tags": {"language": "cze"}},
                {"tags": {"language": "ger"}}
            ]
        }
        
        mock_run.return_value = MagicMock(
            stdout=json.dumps(ffprobe_output),
            returncode=0
        )
        
        langs = get_languages_from_video(Path("/test/video.mkv"), mock_logger)
        
        assert "eng" in langs
        assert "cze" in langs
        assert "ger" in langs
    
    @patch('subprocess.run')
    def test_get_languages_from_video_no_audio(self, mock_run, mock_logger):
        """Test video bez audio stop."""
        mock_run.return_value = MagicMock(
            stdout=json.dumps({"streams": []}),
            returncode=0
        )
        
        langs = get_languages_from_video(Path("/test/video.mkv"), mock_logger)
        
        assert langs == []
    
    @patch('subprocess.run')
    def test_get_languages_from_video_no_language_tag(self, mock_run, mock_logger):
        """Test audio bez language tagu."""
        ffprobe_output = {
            "streams": [
                {"tags": {}},  # Žádný language tag
                {"index": 1}   # Bez tags sekce
            ]
        }
        
        mock_run.return_value = MagicMock(
            stdout=json.dumps(ffprobe_output),
            returncode=0
        )
        
        langs = get_languages_from_video(Path("/test/video.mkv"), mock_logger)
        
        assert langs == []
    
    @patch('subprocess.run')
    def test_get_languages_from_video_ffprobe_error(self, mock_run, mock_logger):
        """Test chyba při ffprobe příkazu."""
        mock_run.side_effect = FileNotFoundError("ffprobe not found")
        
        with pytest.raises(ToolNotFoundError):
            get_languages_from_video(Path("/test/video.mkv"), mock_logger)
    
    @patch('subprocess.run')
    def test_get_languages_from_video_timeout(self, mock_run, mock_logger):
        """Test timeout ffprobe."""
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired("ffprobe", 30)
        
        langs = get_languages_from_video(Path("/test/video.mkv"), mock_logger)
        
        assert langs == []


# ============================================================================
# TESTY - HLEDÁNÍ SOUBORŮ
# ============================================================================

class TestFileFinding:
    """Testy pro hledání video a poster souborů."""
    
    def test_find_poster_jpg(self, temp_dir):
        """Test nalezení JPG posreru."""
        poster = temp_dir / "folder.jpg"
        poster.touch()
        
        config = {
            "files": {
                "poster_names": ["folder.jpg", "folder.png"]
            }
        }
        
        found = find_poster(temp_dir, config)
        
        assert found == poster
    
    def test_find_poster_png(self, temp_dir):
        """Test nalezení PNG posteru."""
        poster = temp_dir / "folder.png"
        poster.touch()
        
        config = {
            "files": {
                "poster_names": ["folder.jpg", "folder.png"]
            }
        }
        
        found = find_poster(temp_dir, config)
        
        assert found == poster
    
    def test_find_poster_not_exists(self, temp_dir):
        """Test když posteru neexistuje."""
        config = {
            "files": {
                "poster_names": ["folder.jpg", "folder.png"]
            }
        }
        
        found = find_poster(temp_dir, config)
        
        assert found is None
    
    def test_find_first_video_mkv(self, temp_dir, mock_logger):
        """Test nalezení MKV videa."""
        video = temp_dir / "movie.mkv"
        video.touch()
        
        config = {
            "files": {
                "video_extensions": [".mkv", ".mp4"],
                "max_depth": 3
            }
        }
        
        found = find_first_video(
            temp_dir,
            [".mkv", ".mp4"],
            3,
            mock_logger
        )
        
        assert found == video
    
    def test_find_first_video_nested(self, temp_dir, mock_logger):
        """Test nalezení videa v podsložce."""
        subdir = temp_dir / "subfolder"
        subdir.mkdir()
        video = subdir / "movie.mkv"
        video.touch()
        
        found = find_first_video(temp_dir, [".mkv"], 3, mock_logger)
        
        assert found == video
    
    def test_find_first_video_max_depth(self, temp_dir, mock_logger):
        """Test ignorování videa mimo limit hloubky."""
        # Vytvoř video v hloubce 4 (mimo max_depth=3)
        deep_dir = temp_dir / "a" / "b" / "c" / "d"
        deep_dir.mkdir(parents=True)
        video = deep_dir / "movie.mkv"
        video.touch()
        
        found = find_first_video(temp_dir, [".mkv"], 3, mock_logger)
        
        assert found is None
    
    def test_find_first_video_not_found(self, temp_dir, mock_logger):
        """Test když video neexistuje."""
        found = find_first_video(temp_dir, [".mkv", ".mp4"], 3, mock_logger)
        
        assert found is None


# ============================================================================
# TESTY - LOGOVÁNÍ
# ============================================================================

class TestLogging:
    """Testy pro setup logování."""
    
    def test_logging_setup_console(self, temp_config, caplog):
        """Test nastavení console loggingu."""
        from language_refactored import setup_logging, load_config
        
        config = load_config(temp_config)
        logger = setup_logging(config)
        
        assert logger is not None
        assert logger.name == "LanguageOverlay"
    
    def test_logging_levels(self, temp_config):
        """Test různé úrovně logování."""
        from language_refactored import setup_logging, load_config
        
        config = load_config(temp_config)
        config["logging"]["level"] = "DEBUG"
        
        logger = setup_logging(config)
        
        assert logger.level == 10  # DEBUG level


# ============================================================================
# INTEGRAČNÍ TESTY
# ============================================================================

class TestIntegration:
    """Integrační testy pro celý workflow."""
    
    def test_full_workflow_with_override(self, temp_dir, temp_config, mock_logger):
        """Test kompletního workflow s override souborem."""
        # Vytvoř movie adresář s plakátem a override souborem
        movie_dir = temp_dir / "Inception"
        movie_dir.mkdir()
        
        poster = movie_dir / "folder.jpg"
        poster.write_bytes(b"dummy")
        
        override = movie_dir / "language.en.cs"
        override.touch()
        
        # Načti konfiguraci a over
        config = yaml.safe_load(temp_config.open())
        
        # Test nalezení posreru
        found_poster = find_poster(movie_dir, config)
        assert found_poster is not None
        
        # Test nalezení jazyků z override
        langs = get_languages_from_override(movie_dir, mock_logger)
        assert langs == ["en", "cs"]


# ============================================================================
# PERFORMANCE TESTS
# ============================================================================

class TestPerformance:
    """Testy výkonu pro kritické funkce."""
    
    def test_find_poster_performance(self, temp_dir):
        """Test výkonu hledání postera."""
        import time
        
        poster = temp_dir / "folder.jpg"
        poster.touch()
        
        config = {"files": {"poster_names": ["folder.jpg"]}}
        
        start = time.time()
        for _ in range(1000):
            find_poster(temp_dir, config)
        elapsed = time.time() - start
        
        # Měl by být rychlý (< 1 sekunda pro 1000 operací)
        assert elapsed < 1.0, f"Hledání postera je pomalé: {elapsed:.3f}s"


# ============================================================================
# FILM DETAIL API (/api/films/detail)
# ============================================================================

class TestFilmDetailApi:
    """Tests for the /films detail endpoint (read-only data, no exiftool)."""

    @pytest.fixture
    def films_client(self, temp_dir, monkeypatch):
        """Flask test client with scan roots pointed at temp_dir."""
        web_app = pytest.importorskip("web_app")
        config = {
            "directories": [str(temp_dir)],
            "files": {"poster_names": ["folder.jpg"], "video_extensions": [".mkv"], "max_depth": 3},
            "tmdb_api_key": "test-key",
            "poster_language": "cs-CZ",
        }
        monkeypatch.setattr(web_app, "get_config", lambda: config)
        yield web_app.app.test_client(), temp_dir, web_app
        try:
            web_app.scheduler.shutdown(wait=False)
        except Exception:
            pass

    def test_missing_directory_returns_400(self, films_client):
        client, _, _ = films_client
        resp = client.get("/api/films/detail")
        assert resp.status_code == 400

    def test_outside_scan_root_returns_403(self, films_client):
        client, temp_dir, _ = films_client
        outside = temp_dir.parent / "outside_root"
        resp = client.get("/api/films/detail", query_string={"directory": str(outside)})
        assert resp.status_code == 403

    def test_missing_poster_reports_reason(self, films_client):
        client, temp_dir, _ = films_client
        movie_dir = temp_dir / "Inception (2010)"
        movie_dir.mkdir()
        resp = client.get("/api/films/detail", query_string={"directory": str(movie_dir)})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "no_poster"
        assert data["reason"] == "missing_poster"
        assert data["source"] == "none"
        assert data["has_poster"] is False
        assert data["tmdb_available"] is True

    def test_override_is_reported_with_languages(self, films_client):
        client, temp_dir, _ = films_client
        movie_dir = temp_dir / "Amelie (2001)"
        movie_dir.mkdir()
        (movie_dir / "language.en.cs").touch()
        resp = client.get("/api/films/detail", query_string={"directory": str(movie_dir)})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["source"] == "override"
        assert data["override"] is True
        assert data["languages"] == ["en", "cs"]

    def test_no_video_reports_missing_video(self, films_client, monkeypatch):
        client, temp_dir, web_app = films_client
        monkeypatch.setattr(web_app, "get_creatortool", lambda *a, **k: "")
        movie_dir = temp_dir / "Empty Folder"
        movie_dir.mkdir()
        (movie_dir / "folder.jpg").write_bytes(b"dummy")
        resp = client.get("/api/films/detail", query_string={"directory": str(movie_dir)})
        data = resp.get_json()
        assert data["reason"] == "missing_video"
        assert data["languages"] == []
        assert data["has_poster"] is True


# ============================================================================
# RUN HISTORY API
# ============================================================================

class TestRunHistoryApi:
    """Tests for /api/run-history and its CSV/JSON export."""

    @pytest.fixture
    def history_client(self, temp_dir, monkeypatch):
        web_app = pytest.importorskip("web_app")
        monkeypatch.setattr(web_app, "RUN_HISTORY_FILE", temp_dir / "run_history.json")
        monkeypatch.setattr(web_app, "get_config", lambda: {"directories": [str(temp_dir)]})
        yield web_app.app.test_client(), web_app
        try:
            web_app.scheduler.shutdown(wait=False)
        except Exception:
            pass

    @staticmethod
    def _record(entry_id, mode, status, started):
        return {
            "id": entry_id, "mode": mode, "status": status,
            "started_at": started, "finished_at": started,
            "duration_s": 12.5, "total": 3, "ok": 2, "skipped": 1,
            "failed": 0, "note": "",
        }

    def test_filter_by_mode_and_status(self, history_client):
        client, web_app = history_client
        web_app._append_run_history(self._record("a1", "manual", "success", "2026-09-16T10:00:00"))
        web_app._append_run_history(self._record("a2", "cron", "error", "2026-09-17T10:00:00"))

        resp = client.get("/api/run-history", query_string={"mode": "cron"})
        data = resp.get_json()
        assert data["total"] == 1
        assert data["entries"][0]["id"] == "a2"

        resp = client.get("/api/run-history", query_string={"status": "success", "from": "2026-09-17", "to": "2026-09-17"})
        assert resp.get_json()["total"] == 0

        resp = client.get("/api/run-history", query_string={"status": "success", "from": "2026-09-16", "to": "2026-09-16"})
        assert resp.get_json()["entries"][0]["id"] == "a1"

    def test_csv_export_contains_rows_and_header(self, history_client):
        client, web_app = history_client
        web_app._append_run_history(self._record("a1", "manual", "success", "2026-09-16T10:00:00"))
        resp = client.get("/api/run-history/export", query_string={"format": "csv"})
        assert resp.status_code == 200
        assert "attachment" in resp.headers["Content-Disposition"]
        text = resp.get_data(as_text=True)
        assert text.splitlines()[0].startswith("id,started_at,finished_at")
        assert "a1" in text

    def test_json_export_respects_filters(self, history_client):
        client, web_app = history_client
        web_app._append_run_history(self._record("a1", "manual", "success", "2026-09-16T10:00:00"))
        web_app._append_run_history(self._record("a2", "cron", "error", "2026-09-17T10:00:00"))
        resp = client.get("/api/run-history/export", query_string={"format": "json", "mode": "manual"})
        payload = resp.get_json()
        assert payload["total"] == 1
        assert payload["entries"][0]["id"] == "a1"

    def test_status_counters_mapping(self, history_client):
        _, web_app = history_client
        counts = web_app._count_directory_statuses(["ok", "no_poster", "already_done", "failed"])
        assert counts == {"ok": 1, "skipped": 2, "failed": 1}


# ============================================================================
# THUMBNAIL (size=original)
# ============================================================================

class TestThumbnailOriginal:
    """The /films lightbox requests size=original and must get the untouched file."""

    def test_original_returns_file_bytes(self, temp_dir, monkeypatch):
        web_app = pytest.importorskip("web_app")
        from PIL import Image

        movie_dir = temp_dir / "Film"
        movie_dir.mkdir()
        poster = movie_dir / "folder.jpg"
        Image.new("RGB", (1200, 1800), (10, 20, 30)).save(poster, quality=90)

        monkeypatch.setattr(web_app, "get_config", lambda: {
            "directories": [str(temp_dir)],
            "files": {"poster_names": ["folder.jpg"]},
        })
        client = web_app.app.test_client()
        try:
            resp = client.get("/api/thumbnail", query_string={"path": str(movie_dir), "size": "original"})
            assert resp.status_code == 200
            assert resp.mimetype == "image/jpeg"
            assert resp.get_data() == poster.read_bytes()
        finally:
            try:
                web_app.scheduler.shutdown(wait=False)
            except Exception:
                pass


# ============================================================================
# PROCESS DIRECTORY STATUS
# ============================================================================

class TestProcessDirectoryStatus:
    """process_directory() reports a status string used for run statistics."""

    def test_no_poster_status(self, temp_dir, mock_logger):
        from language_refactored import process_directory
        config = {"files": {"poster_names": ["folder.jpg"]}}
        assert process_directory(temp_dir, config, mock_logger) == "no_poster"


# ============================================================================
# PYTEST KONFIGURACE
# ============================================================================

def pytest_configure(config):
    """Konfigurace pytest."""
    config.addinivalue_line(
        "markers",
        "slow: označuje pomalé testy"
    )
    config.addinivalue_line(
        "markers",
        "integration: označuje integrační testy"
    )


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
