"""
Real-time Speech-to-Text streaming engine using Google Gemini Live API.

Supports bidirectional WebSocket audio streaming (gemini-3.5-transcribe-live)
with interim partial subtitles, smart/verbatim transcription formatting,
and zero-latency turn finalization.
"""

import asyncio
import logging
import threading
import time
from typing import Dict, Any, Optional, Callable, List


def classify_gemini_error(err: Optional[Exception]) -> str:
    """Classify exception from Google GenAI / Gemini Live into actionable category.

    Returns:
        One of: 'QUOTA_EXCEEDED', 'INVALID_API_KEY', 'SERVICE_UNAVAILABLE', 'NETWORK_ERROR', 'UNKNOWN'
    """
    if err is None:
        return "UNKNOWN"

    msg = str(err).lower()
    code = getattr(err, "code", None)
    status = getattr(err, "status", "")
    status_str = str(status).lower()

    # 1. Quota / Rate Limit (429)
    if code == 429 or "429" in msg or "quota" in msg or "resource_exhausted" in msg or "resourceexhausted" in status_str:
        return "QUOTA_EXCEEDED"

    # 2. Invalid API Key / Authentication (400 / 401 / 403)
    if code in [400, 401, 403] or "api_key_invalid" in msg or "permission_denied" in msg or "unauthenticated" in msg or "invalid api key" in msg or "permissiondenied" in status_str:
        return "INVALID_API_KEY"

    # 3. Google Service Unavailable / Internal Server Error (500, 502, 503, 504)
    if code in [500, 502, 503, 504] or "unavailable" in msg or "503" in msg or "server error" in msg:
        return "SERVICE_UNAVAILABLE"

    # 4. Network / Connection / DNS / Timeout Error
    if isinstance(err, (TimeoutError, ConnectionError, OSError)) or "timeout" in msg or "connection" in msg or "gaierror" in msg or "network" in msg or "timed out" in msg:
        return "NETWORK_ERROR"

    return "UNKNOWN"


class GeminiLiveEngine:
    """Manages Live API WebSocket session for real-time PCM audio transcription."""

    def __init__(self) -> None:
        """Initialize Gemini Live STT engine state."""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._audio_queue: Optional[asyncio.Queue] = None
        self._session = None
        self._is_active: bool = False
        self._lock = threading.Lock()

        self.on_interim_text: Optional[Callable[[str], None]] = None
        self.on_final_text: Optional[Callable[[str], None]] = None
        self.on_error: Optional[Callable[[Exception], None]] = None
        self.on_stream_stalled: Optional[Callable[[str], None]] = None
        self.last_error: Optional[Exception] = None
        self.last_text_received_time: float = 0.0
        self._session_generation: int = 0

        self.current_model: str = "gemini-3.5-transcribe-live"
        self.current_mode: str = "SMART"
        self.committed_text: str = ""
        self.current_turn_text: str = ""
        self.accumulated_text: str = ""
        self.last_interim_text: str = ""
        self._stream_end_requested: bool = False
        self._final_event: threading.Event = threading.Event()

    def is_active(self) -> bool:
        """Check if an active streaming session is running.

        Returns:
            True if session is actively streaming audio, False otherwise.
        """
        return self._is_active

    def start_session(
        self,
        api_key: str,
        config: Dict[str, Any],
        on_interim_text: Optional[Callable[[str], None]] = None,
        on_final_text: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        on_stream_stalled: Optional[Callable[[str], None]] = None,
        initial_pcm_bytes: Optional[bytes] = None,
        initial_committed_text: str = ""
    ) -> bool:
        """Start a new bidirectional streaming session in a dedicated background thread."""
        with self._lock:
            if self._is_active:
                logging.warning("GeminiLiveEngine: Session is already active.")
                return True

            self._session_generation += 1
            gen_id = self._session_generation
            self.on_interim_text = on_interim_text
            self.on_final_text = on_final_text
            self.on_error = on_error
            self.on_stream_stalled = on_stream_stalled
            self.last_error = None
            self.last_text_received_time = time.monotonic()
            self.current_model = config.get("gemini_live_model", "gemini-3.5-transcribe-live")
            self.current_mode = config.get("gemini_live_mode", "SMART")
            self.committed_text = (initial_committed_text or "").strip()
            self.current_turn_text = ""
            self.accumulated_text = self.committed_text
            self.last_interim_text = ""
            self._is_active = True
            self._stream_end_requested = False
            self._final_event = threading.Event()

            ready_event = threading.Event()
            self._thread = threading.Thread(
                target=self._run_event_loop,
                args=(api_key, config, ready_event, gen_id, initial_pcm_bytes),
                daemon=True,
                name="GeminiLiveEngineThread"
            )
            self._thread.start()

            # Wait for event loop initialization
            ready_event.wait(timeout=3.0)
            return True

    def _run_event_loop(
        self,
        api_key: str,
        config: Dict[str, Any],
        ready_event: threading.Event,
        gen_id: int = 0,
        initial_pcm_bytes: Optional[bytes] = None
    ) -> None:
        """Entry point for the dedicated background asyncio event loop thread."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        if gen_id == self._session_generation:
            self._loop = loop
        ready_event.set()

        try:
            loop.run_until_complete(self._session_lifecycle(api_key, config, gen_id, initial_pcm_bytes))
        except Exception as e:
            if gen_id == self._session_generation:
                self.last_error = e
                logging.error(f"GeminiLiveEngine event loop error: {e}", exc_info=True)
                if self.on_error:
                    self.on_error(e)
        finally:
            if gen_id == self._session_generation:
                self._is_active = False
                self._final_event.set()
            try:
                loop.close()
            except Exception:
                pass
            logging.info("GeminiLiveEngine event loop terminated.")

    async def _session_lifecycle(
        self,
        api_key: str,
        config: Dict[str, Any],
        gen_id: int = 0,
        initial_pcm_bytes: Optional[bytes] = None
    ) -> None:
        """Manage WebSocket connection, authentication, and task lifecycles."""
        audio_queue: asyncio.Queue = asyncio.Queue()
        if gen_id == self._session_generation:
            self._audio_queue = audio_queue
        from google import genai
        from google.genai import types

        lang = config.get("language", "auto")
        lang_codes: List[str] = []
        if lang and lang != "auto":
            lang_codes = [lang]

        mode_setting = self.current_mode.upper() if self.current_mode in ["SMART", "VERBATIM"] else "SMART"

        try:
            audio_transcription_cfg = types.AudioTranscriptionConfig(
                language_codes=lang_codes,
                mode=mode_setting
            )
        except Exception:
            audio_transcription_cfg = types.AudioTranscriptionConfig(
                language_codes=lang_codes
            )

        realtime_cfg = None
        try:
            realtime_cfg = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=True
                )
            )
        except Exception:
            realtime_cfg = None

        connect_kwargs: Dict[str, Any] = {
            "response_modalities": ["TEXT"],
            "input_audio_transcription": audio_transcription_cfg,
            "temperature": 0.0,
        }
        if realtime_cfg is not None:
            connect_kwargs["realtime_input_config"] = realtime_cfg

        try:
            connect_config = types.LiveConnectConfig(**connect_kwargs)
        except Exception:
            connect_kwargs.pop("temperature", None)
            connect_kwargs.pop("realtime_input_config", None)
            connect_config = types.LiveConnectConfig(**connect_kwargs)

        client = genai.Client(api_key=api_key)
        logging.info(f"GeminiLiveEngine: Connecting to Live API (model='{self.current_model}', mode='{mode_setting}')...")

        try:
            async with client.aio.live.connect(model=self.current_model, config=connect_config) as session:
                self._session = session
                logging.info("GeminiLiveEngine: WebSocket connection established successfully.")

                if realtime_cfg is not None:
                    try:
                        await session.send_realtime_input(activity_start=types.ActivityStart())
                        logging.info("GeminiLiveEngine: Sent manual activity_start signal.")
                    except Exception as e:
                        logging.debug(f"GeminiLiveEngine activity_start skipped: {e}")

                sender_task = asyncio.create_task(self._sender_loop(session, audio_queue, gen_id, initial_pcm_bytes))
                receiver_task = asyncio.create_task(self._receiver_loop(session, gen_id))

                done, pending = await asyncio.wait(
                    {sender_task, receiver_task},
                    return_when=asyncio.FIRST_COMPLETED
                )

                if sender_task in done and self._stream_end_requested:
                    # Normal finish: wait for receiver_task to collect final transcription and turn_complete
                    if not receiver_task.done():
                        try:
                            await asyncio.wait_for(receiver_task, timeout=5.0)
                        except asyncio.TimeoutError:
                            logging.warning("GeminiLiveEngine: Receiver task timed out waiting for server completion.")
                            receiver_task.cancel()
                else:
                    # Unexpected early termination of receiver or sender mid-recording!
                    for task in pending:
                        task.cancel()
                    if not self._stream_end_requested and gen_id == self._session_generation:
                        reason = "stream_closed" if receiver_task in done else "send_error"
                        logging.warning(f"GeminiLiveEngine: Live stream terminated unexpectedly mid-session ({reason}).")
                        if self.last_error is None:
                            self.last_error = RuntimeError(f"Live stream terminated unexpectedly ({reason})")
                        self._is_active = False
                        if self.on_stream_stalled:
                            self.on_stream_stalled(reason)

        except Exception as err:
            self.last_error = err
            logging.error(f"GeminiLiveEngine connection exception: {err}", exc_info=True)
            if self.on_error:
                self.on_error(err)
            raise

    async def _sender_loop(
        self,
        session: Any,
        audio_queue: Optional[asyncio.Queue] = None,
        gen_id: int = 0,
        initial_pcm_bytes: Optional[bytes] = None
    ) -> None:
        """Stream PCM audio chunks from optional initial replay and live queue to WebSocket."""
        from google.genai import types
        q = audio_queue or self._audio_queue

        if initial_pcm_bytes:
            logging.info(f"GeminiLiveEngine: Streaming {len(initial_pcm_bytes)} buffered PCM bytes at normal pace...")
            chunk_sz = 4096
            for idx in range(0, len(initial_pcm_bytes), chunk_sz):
                if not self._is_active or (gen_id != 0 and gen_id != self._session_generation):
                    return
                try:
                    await session.send_realtime_input(
                        audio=types.Blob(
                            data=initial_pcm_bytes[idx:idx + chunk_sz],
                            mime_type="audio/pcm;rate=16000"
                        )
                    )
                except Exception as e:
                    self.last_error = e
                    logging.error(f"GeminiLiveEngine replay send error: {e}")
                    if self.on_error:
                        self.on_error(e)
                    return
                await asyncio.sleep(0.125)

        while self._is_active and (gen_id == 0 or gen_id == self._session_generation):
            try:
                # Wait for audio chunk with small timeout to allow checking self._is_active
                chunk = await asyncio.wait_for(q.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue

            if chunk is None:
                # Sentinel signaling stream end
                logging.info("GeminiLiveEngine: Sending activity_end and audio_stream_end signals.")
                try:
                    await session.send_realtime_input(activity_end=types.ActivityEnd())
                except Exception as e:
                    logging.debug(f"GeminiLiveEngine error sending activity_end: {e}")
                try:
                    await session.send_realtime_input(audio_stream_end=True)
                except Exception as e:
                    logging.warning(f"GeminiLiveEngine error sending stream end: {e}")
                break

            try:
                await session.send_realtime_input(
                    audio=types.Blob(
                        data=chunk,
                        mime_type="audio/pcm;rate=16000"
                    )
                )
            except Exception as e:
                self.last_error = e
                logging.error(f"GeminiLiveEngine send error: {e}")
                if self.on_error:
                    self.on_error(e)
                break

    @staticmethod
    def _normalize_for_compare(text: str) -> str:
        """Normalize whitespace and case for duplicate/overlap detection."""
        return " ".join(text.strip().lower().split())

    @classmethod
    def _is_cumulative_revision(cls, base: str, candidate: str) -> bool:
        """Detect when candidate is a cumulative full-session transcript revising base."""
        base_words = [w.lower().strip(".,;:!?¿¡\"'") for w in base.split() if w.strip(".,;:!?¿¡\"'")]
        cand_words = [w.lower().strip(".,;:!?¿¡\"'") for w in candidate.split() if w.strip(".,;:!?¿¡\"'")]
        if not base_words or not cand_words:
            return False

        norm_base = " ".join(base_words)
        norm_cand = " ".join(cand_words)
        if norm_cand.startswith(norm_base):
            return True

        if len(base_words) >= 5 and len(cand_words) >= int(len(base_words) * 0.8):
            if base_words[:5] == cand_words[:5]:
                return True
            prefix_len = min(10, len(base_words), len(cand_words))
            matches = sum(1 for i in range(prefix_len) if base_words[i] == cand_words[i])
            if matches >= max(4, int(prefix_len * 0.8)):
                return True

        return False

    @classmethod
    def _join_segments(cls, base: str, addition: str) -> str:
        """Join two transcript segments while preventing cumulative or overlapping duplicates."""
        base_clean = base.strip()
        add_clean = addition.strip()
        if not add_clean:
            return base_clean
        if not base_clean:
            return add_clean

        if cls._is_cumulative_revision(base_clean, add_clean):
            return add_clean
        if cls._is_cumulative_revision(add_clean, base_clean):
            return base_clean

        norm_base = cls._normalize_for_compare(base_clean)
        norm_add = cls._normalize_for_compare(add_clean)
        if not norm_add:
            return base_clean

        # Exact suffix duplicate (e.g. server re-emitted the previous finalized sentence)
        if norm_base.endswith(norm_add):
            return base_clean

        # Word-level overlap check between tail of base and head of addition
        base_words = base_clean.split()
        add_words = add_clean.split()
        max_overlap = min(len(base_words), len(add_words), 30)
        overlap = 0
        for k in range(max_overlap, 0, -1):
            tail = [w.lower().strip(".,;:!?¿¡\"'") for w in base_words[-k:]]
            head = [w.lower().strip(".,;:!?¿¡\"'") for w in add_words[:k]]
            if tail == head:
                overlap = k
                break

        if overlap > 0:
            remaining_words = add_words[overlap:]
            if not remaining_words:
                return base_clean
            return f"{base_clean} {' '.join(remaining_words)}"

        return f"{base_clean} {add_clean}"

    @classmethod
    def _merge_turn_update(cls, current_turn: str, incoming: str) -> str:
        """Merge an unfinalized or revised input_transcription chunk into current_turn."""
        cur_clean = current_turn.strip()
        inc_clean = incoming.strip()
        if not inc_clean:
            return cur_clean
        if not cur_clean:
            return inc_clean

        norm_cur = cls._normalize_for_compare(cur_clean)
        norm_inc = cls._normalize_for_compare(inc_clean)

        # Cumulative revision: incoming supersedes current_turn
        if norm_inc.startswith(norm_cur):
            return inc_clean
        if norm_cur.startswith(norm_inc):
            return inc_clean if len(inc_clean) >= len(cur_clean) * 0.6 else cur_clean

        return cls._join_segments(cur_clean, inc_clean)

    def _get_full_transcript(self) -> str:
        """Return combined committed turns and current active turn."""
        return self._join_segments(self.committed_text, self.current_turn_text)

    def _handle_input_transcription(self, text: str, finished: bool = False) -> str:
        """Process an input_transcription event and return updated full transcript."""
        if text:
            if finished and self.current_turn_text:
                norm_cur = self._normalize_for_compare(self.current_turn_text)
                norm_inc = self._normalize_for_compare(text)
                if norm_inc.startswith(norm_cur) or len(norm_inc) >= len(norm_cur):
                    turn_text = text.strip()
                else:
                    turn_text = self._merge_turn_update(self.current_turn_text, text)
            else:
                turn_text = self._merge_turn_update(self.current_turn_text, text)

            if finished:
                self.committed_text = self._join_segments(self.committed_text, turn_text)
                self.current_turn_text = ""
            else:
                self.current_turn_text = turn_text
        elif finished and self.current_turn_text:
            self.committed_text = self._join_segments(self.committed_text, self.current_turn_text)
            self.current_turn_text = ""

        self.accumulated_text = self._get_full_transcript()
        return self.accumulated_text

    async def _receiver_loop(self, session: Any, gen_id: int = 0) -> None:
        """Receive real-time transcription events from WebSocket server."""
        try:
            async for response in session.receive():
                if gen_id and gen_id != self._session_generation:
                    break
                server_content = response.server_content
                if not server_content:
                    continue

                # 1. Speculative interim hypothesis (live typing feedback)
                if server_content.interim_input_transcription:
                    interim = server_content.interim_input_transcription.text
                    if interim:
                        self.last_text_received_time = time.monotonic()
                        self.last_interim_text = interim
                        if self.on_interim_text and self._is_active:
                            self.on_interim_text(interim)

                # 2. Authoritative transcript segment (with finished flag handling)
                if server_content.input_transcription:
                    final_part = server_content.input_transcription.text or ""
                    is_finished = bool(getattr(server_content.input_transcription, "finished", False))
                    if final_part:
                        self.last_text_received_time = time.monotonic()
                        self.last_interim_text = ""
                    if final_part or is_finished:
                        full_text = self._handle_input_transcription(final_part, finished=is_finished)
                        if full_text and self.on_final_text and self._is_active:
                            self.on_final_text(full_text)
                    if self._stream_end_requested and is_finished:
                        if gen_id == 0 or gen_id == self._session_generation:
                            self._final_event.set()
                        break

                # 3. Server turn completion signal
                if server_content.turn_complete:
                    logging.info("GeminiLiveEngine: Server turn_complete received.")
                    if self.current_turn_text:
                        full_text = self._handle_input_transcription("", finished=True)
                        if full_text and self.on_final_text and self._is_active:
                            self.on_final_text(full_text)
                    if self._stream_end_requested:
                        if gen_id == 0 or gen_id == self._session_generation:
                            self._final_event.set()
                        break

        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.last_error = e
            logging.error(f"GeminiLiveEngine receive error: {e}")
            if self.on_error:
                self.on_error(e)
        finally:
            if gen_id == 0 or gen_id == self._session_generation:
                self._final_event.set()

    def send_audio_chunk(self, pcm_bytes: bytes) -> None:
        """Enqueue PCM audio chunk for live streaming.

        Args:
            pcm_bytes: Raw 16-bit 16kHz PCM audio bytes.
        """
        if not self._is_active or not self._loop or not self._audio_queue:
            return

        try:
            self._loop.call_soon_threadsafe(self._audio_queue.put_nowait, pcm_bytes)
        except Exception as e:
            logging.debug(f"GeminiLiveEngine failed to enqueue audio chunk: {e}")

    def stop_session(self, timeout: float = 3.5) -> str:
        """Signal end of audio stream, wait for final transcript, and close session.

        Args:
            timeout: Maximum seconds to wait for final server response.

        Returns:
            Full accumulated finalized transcript text.
        """
        with self._lock:
            if not self._is_active:
                return self.accumulated_text.strip()

            logging.info("GeminiLiveEngine: Stopping session and requesting finalization...")
            self._stream_end_requested = True
            if self._loop and self._audio_queue:
                self._loop.call_soon_threadsafe(self._audio_queue.put_nowait, None)

            # Wait for final server transcription event with safe timeout
            self._final_event.wait(timeout=timeout)

            self._is_active = False
            if self.last_interim_text and self.last_interim_text.strip():
                self.accumulated_text = self._join_segments(self.accumulated_text, self.last_interim_text)
                self.last_interim_text = ""
            result = self.accumulated_text.strip()
            logging.info(f"GeminiLiveEngine: Session stopped. Final transcript: '{result}'")
            return result

    @classmethod
    def transcribe_audio_sync(
        cls,
        api_key: str,
        config: Dict[str, Any],
        pcm_bytes: bytes,
        on_interim_text: Optional[Callable[[str], None]] = None,
        on_final_text: Optional[Callable[[str], None]] = None
    ) -> str:
        """Transcribe buffered 16kHz PCM audio using a fresh Live WebSocket session at normal pace."""
        if not api_key or not pcm_bytes:
            return ""

        temp_engine = cls()
        audio_duration = len(pcm_bytes) / 32000.0
        temp_engine.start_session(
            api_key=api_key,
            config=config,
            on_interim_text=on_interim_text,
            on_final_text=on_final_text,
            initial_pcm_bytes=pcm_bytes
        )
        result = temp_engine.stop_session(timeout=max(8.0, audio_duration + 8.0))
        if temp_engine.last_error:
            raise temp_engine.last_error
        return result
