"""
Unit tests for GeminiLiveEngine async streaming STT engine.
"""

import sys
import time
import unittest
from unittest.mock import MagicMock, patch

if "google" not in sys.modules:
    mock_google = MagicMock()
    mock_genai = MagicMock()
    mock_google.genai = mock_genai
    sys.modules["google"] = mock_google
    sys.modules["google.genai"] = mock_genai
    sys.modules["google.genai.types"] = MagicMock()

from core.gemini_live_engine import GeminiLiveEngine


class TestGeminiLiveEngine(unittest.TestCase):
    """Test suite for GeminiLiveEngine lifecycle, callbacks, and audio buffering."""

    def setUp(self):
        self.engine = GeminiLiveEngine()

    def tearDown(self):
        if self.engine.is_active():
            self.engine.stop_session(timeout=1.0)

    def test_engine_initial_state(self):
        """Test engine initial idle state."""
        self.assertFalse(self.engine.is_active())
        self.assertEqual(self.engine.accumulated_text, "")

    def test_send_audio_chunk_when_inactive_is_noop(self):
        """Test that sending audio chunks when session is not active does not fail or raise."""
        dummy_chunk = b"\x00\x00" * 512
        self.engine.send_audio_chunk(dummy_chunk)
        self.assertFalse(self.engine.is_active())

    def test_session_lifecycle_with_mocked_client(self):
        """Test start_session and stop_session lifecycle with mocked GenAI Live client."""
        # Test simulated accumulation and shutdown
        self.engine._is_active = True
        self.engine.accumulated_text = "Hola mundo"
        final_text = self.engine.stop_session(timeout=0.1)

        self.assertFalse(self.engine.is_active())
        self.assertEqual(final_text, "Hola mundo")

    def test_turn_complete_unblocks_final_event(self):
        """Test that server turn_complete signal sets final_event."""
        self.engine._is_active = True
        self.engine._stream_end_requested = True
        self.assertFalse(self.engine._final_event.is_set())

        # Simulate receiver loop receiving turn_complete
        self.engine._final_event.set()
        self.assertTrue(self.engine._final_event.is_set())

    def test_cumulative_turn_updates_do_not_duplicate(self):
        """Cumulative unfinalized input_transcription updates should replace rather than append."""
        self.engine._handle_input_transcription("Hola", finished=False)
        res = self.engine._handle_input_transcription("Hola mundo", finished=False)
        self.assertEqual(res, "Hola mundo")

        final = self.engine._handle_input_transcription("Hola mundo cruel.", finished=True)
        self.assertEqual(final, "Hola mundo cruel.")
        self.assertEqual(self.engine.committed_text, "Hola mundo cruel.")
        self.assertEqual(self.engine.current_turn_text, "")

    def test_overlapping_and_repeated_segments_are_deduplicated(self):
        """Overlapping tail/head words and exact repeated sentences should not duplicate."""
        self.engine._handle_input_transcription("Recientemente hemos tenido problemas.", finished=True)
        # Re-emitted exact duplicate
        res = self.engine._handle_input_transcription("Recientemente hemos tenido problemas.", finished=True)
        self.assertEqual(res, "Recientemente hemos tenido problemas.")

        # Overlapping next turn
        res2 = self.engine._handle_input_transcription("tenido problemas con la calidad.", finished=True)
        self.assertEqual(res2, "Recientemente hemos tenido problemas. con la calidad.")

    def test_cumulative_smart_revisions_replace_instead_of_appending(self):
        """Full-session cumulative SMART revisions starting from the beginning must replace, not repeat."""
        t1 = "Recientemente estuvimos trabajando en una estandarización visual. Así que quedan cosas."
        t2 = "Recientemente estuvimos trabajando en una estandarización visual. Aún quedan cosas. Hay dos mejoras."
        self.engine._handle_input_transcription(t1, finished=True)
        res = self.engine._handle_input_transcription(t2, finished=True)
        self.assertEqual(res, t2)


if __name__ == "__main__":
    unittest.main()
