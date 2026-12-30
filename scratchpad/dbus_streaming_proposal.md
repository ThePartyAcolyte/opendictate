# Propuesta Técnica: Streaming de Transcripción en Tiempo Real vía D-Bus en OpenDictate

## 1. Alcance y Principios de Diseño
- **Ámbito estricto:** Limitado exclusivamente al demonio central y módulos de OpenDictate (`opendictate-daemon.py`, `core/dbus_service.py`, `opendictate-client.py`).
- **No intervención de pegado:** La lógica de inyección de teclado (`execute_paste`) se mantiene intacta.
- **Sin dependencias externas:** No se modifica ningún archivo fuera del repositorio de OpenDictate.
- **Enfoque de provisión de API:** Implementar y garantizar todas las herramientas y eventos D-Bus necesarios para que cualquier aplicación cliente externa pueda reservar el turno de audio y consumir la transcripción en vivo de forma reactiva y acumulativa.

---

## 2. Arquitectura de Streaming Reactivo Acumulativo

```
+-----------------------------------------------------------------------------------+
|                        CICLO DE VIDA D-BUS DE OPENDICTATE                         |
+-----------------------------------------------------------------------------------+

   [ Aplicación Externa ]                                 [ OpenDictate Daemon ]
             |                                                       |
   (1)       | ---- ReserveCaptureSession(options) ----------------> | (Arma reserva en memoria)
             |<---- SessionReserved(session_id, app, color) -------- |
             |                                                       |
   (2)       | [ Usuario pulsa atajo global o inicia captura ]       |
             |<---- SessionStarted(session_id) --------------------- | (Notifica inicio activo)
             |                                                       |
   (3)       |      [ Bucle de Audio / Gemini Live STT / Whisper ]   |
             |<---- InterimText(session_id, buffer_actual) --------- | (Emitido tras cada hipótesis)
             |<---- InterimText(session_id, buffer_revisado) ------- | (Actualización retroactiva)
             |                                                       |
   (4)       | [ Usuario detiene dictado o VAD detecta fin ]         |
             |<---- SessionFinished(session_id, raw, processed) ---- | (Entrega texto consolidado)
             |                                                       |
             v                                                       v
```

### Características Técnicas del Streaming:
1. **Naturaleza Acumulativa (Retroactiva):**
   - La señal D-Bus `InterimText(session_id, interim_text)` transmite el **buffer completo acumulado** de la elocución en curso.
   - En **Gemini Live STT**, esto permite que las revisiones contextuales (cuando el modelo reevalúa lo recién transcrito a la luz de las palabras subsiguientes) se reflejen íntegramente en la aplicación cliente sin requerir cálculo de deltas o reconciliaciones en el cliente.
   - En **Faster-Whisper local**, emite el texto consolidado acumulado tras cada corte VAD procesado.
   - Durante la **limpieza por IA** (`_llm_clean_loop`), si está activada, emite los fragmentos refinados a medida que fluyen desde el modelo de lenguaje.
2. **Opciones de Reserva Extendidas (`options`):**
   - Permitir a la aplicación cliente pasar banderas opcionales en el diccionario `options` de `ReserveCaptureSession`:
     - `hide_bubble`: Si es `true`, el demonio no despliega el OSD flotante de GTK, permitiendo que la aplicación cliente gestione exclusivamente la visualización del texto en su propia interfaz.
     - `ai_processing`: Habilitar o deshabilitar post-procesamiento LLM por sesión.
     - `ai_prompt`: Prompt de contexto personalizado para la sesión.
3. **Manejo de Cancelación y Limpieza:**
   - Si la sesión se cancela durante la grabación, se emite `InterimText(session_id, "")` para que el cliente limpie su estado provisional, seguido de `SessionCancelled(session_id)`.

---

## 3. Plan de Cambios Detallado en OpenDictate

### A. `opendictate-daemon.py`
1. **Emisión de `SessionStarted` al enlazar sesión armada:**
   - En `start_recording()`, al vincular `self.reserved_dbus_session` con `self.active_dbus_session_id`, invocar `self.dbus_service.emit_session_started(self.active_dbus_session_id)`.
2. **Emisión en tiempo real de `InterimText` en todos los motores:**
   - En `_on_live_interim_text(self, interim: str)`: emitir `emit_interim_text` con la cadena proyectada (`display`).
   - En `_on_live_final_text(self, final_text: str)`: emitir `emit_interim_text` con el texto confirmado (`final_text`).
   - En `_transcribe_vad_chunk`: emitir `emit_interim_text` con `self.confirmed_text` tras transcribir el corte de audio.
   - En `_llm_clean_loop`: emitir `emit_interim_text` durante el streaming de tokens de limpieza.
3. **Soporte de bandera `hide_bubble` por sesión:**
   - Respetar `self.dbus_session_options.get("hide_bubble", False)` para evitar mapear la ventana OSD si el cliente lo solicita.
4. **Manejo robusto de cancelación directa:**
   - En `action_cancel()`, emitir `emit_interim_text(sid, "")` y `emit_session_cancelled(sid)` tanto para sesiones reservadas como para sesiones D-Bus directas.

### B. `core/dbus_service.py`
- Verificar y documentar formalmente las firmas de métodos y señales.
- Asegurar que `emit_interim_text` maneje con seguridad casos donde `session_id` esté vacío o nulo.

### C. `opendictate-client.py`
- Añadir comandos de prueba CLI para desarrolladores:
  - `opendictate-client --dbus-reserve [app_name]`
  - `opendictate-client --dbus-release [session_id]`
  - `opendictate-client --dbus-monitor` (para verificar la recepción de señales `InterimText` directamente en terminal).

---

## 4. Validación y Pruebas
1. Ejecución de pruebas unitarias existentes:
   `~/.local/share/opendictate/.venv/bin/python -m unittest discover tests/`
2. Simulación D-Bus mediante `gdbus monitor --session --dest org.kirulab.OpenDictate` para verificar la cadencia y contenido de las señales `InterimText`.
3. Verificación de no-regresión en el modo de uso normal (atajos globales, burbuja GTK y pegado estándar).
