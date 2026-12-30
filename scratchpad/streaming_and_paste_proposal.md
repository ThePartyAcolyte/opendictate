# Propuesta Técnica: Diagnóstico de Pegado en Oneship y Streaming de Transcripción en Tiempo Real

## 1. Resumen Ejecutivo

Este documento aborda dos requerimientos fundamentales planteados para OpenDictate en el entorno de escritorio Omarchy:
1. **Diagnóstico y solución del fallo de pegado/enter automático** al dictar sobre cajas de texto dentro de Oneship (aplicación Tauri / WebKitGTK en modo desarrollo).
2. **Evolución del sistema de reserva de turnos (D-Bus)** hacia un modelo de **streaming reactivo en tiempo real**, permitiendo a clientes como Oneship absorber directamente los fragmentos de transcripción acumulativos (Gemini Live STT / Whisper) e insertarlos en la interfaz sin depender del portapapeles ni de pulsaciones de teclado simuladas.

---

## 2. Diagnóstico: ¿Por qué falla el pegado automático en Oneship?

Al inspeccionar los registros del demonio (`daemon.log`) durante el último dictado sobre Oneship:
```
2026-09-25 18:24:32,342 - INFO - Restored Hyprland window focus via Lua socket: address='0x56b332eefd20', class='oneship'
2026-09-25 18:24:32,497 - INFO - Executing paste: target_class='oneship', is_terminal=False, auto_send=True
2026-09-25 18:24:32,574 - INFO - Sending standard paste shortcut (Ctrl+V) via wtype
2026-09-25 18:24:32,748 - INFO - Auto-send: emitting Return key via wtype
```

Se identificaron tres causas concurrentes:

### A. Latencia de Modificadores en Wayland Virtual Keyboard (`wtype`)
OpenDictate ejecuta `wtype -M ctrl -s 20 -k v -s 20 -m ctrl`.
En WebKitGTK nativo sobre Wayland (Tauri), una ventana de 20 ms para la activación del modificador `Ctrl` es con frecuencia inferior a la tasa de refresco del bucle de eventos del asiento Wayland (`wl_keyboard.modifiers`). Como resultado, el evento `keydown: v` se procesa antes de que el mapa de modificadores registre `Ctrl`, o WebKitGTK ignora la pulsación sintética de pegado por falta de interacción de usuario directa.

### B. Carrera en la Oferta de Datos del Portapapeles (`wl-copy`)
`wl-copy` se bifurca en segundo plano para servir la selección `clipboard`. Con un retardo de apenas 50 ms entre `wl-copy` y `wtype`, aplicaciones de navegador complejas como WebKitGTK aún no han recibido o sincronizado la notificación `data_device.data_offer` emitida por Hyprland.

### C. Desfase de Foco Interno en el Elemento `<textarea>`
Cuando el OSD flotante de OpenDictate se muestra durante la grabación, Hyprland o la pila gráfica pueden deseleccionar el elemento de entrada activo dentro del DOM de WebKitGTK. Aunque `restore_window_focus` devuelve el foco a la ventana OS (`0x56b332eefd20`), el cursor interno del `<textarea>` no siempre recupera el foco de edición activo a tiempo antes de la emisión de `Ctrl+V`.

---

## 3. Plan de Mejora del Pegado Tradicional (`execute_paste`)

Para garantizar que el pegado genérico funcione de manera confiable en Oneship y otras aplicaciones basadas en WebKit/Chromium:
1. **Ajuste de tiempos de estabilización en Wayland:**
   - Incrementar el tiempo de estabilización tras `wl-copy` de 50 ms a 100 ms.
   - Aumentar el retardo de pulsación de modificadores en `wtype` de 20 ms a 50 ms (`-M ctrl -s 50 -k v -s 50 -m ctrl`).
2. **Reintento adaptativo o fallback a `ydotool`:**
   - Si `ydotool` está disponible a través de `ydotoold`, emplear eventos a nivel de kernel (`/dev/uinput`) cuando la clase de ventana coincida con aplicaciones WebKit/Tauri conocidas.
3. **Escritura directa opcional (`wtype <texto>`):**
   - Para campos que no acepten `Ctrl+V`, permitir inyección de caracteres directa vía `wtype`.

---

## 4. Arquitectura de Streaming en Tiempo Real vía D-Bus

La solución más robusta y elegante —y la que solicitas expresamente— consiste en **eliminar la necesidad de simular el pegado por teclado** en aplicaciones integradas mediante la reserva de sesión y la transmisión continua de texto.

```
+-----------------------------------------------------------------------------------+
|                            FLUJO DE STREAMING D-BUS                               |
+-----------------------------------------------------------------------------------+

   [ Oneship / Cliente ]                                 [ OpenDictate Daemon ]
             |                                                       |
             | ---- ReserveCaptureSession({session_id, app}) ------> | (Arma reserva)
             |                                                       |
             | [ Usuario presiona atajo o botón de micrófono ]       |
             |                                                       |
             |<---- SessionStarted(session_id) --------------------- | (Inicia captura)
             |                                                       |
             |      [ Bucle de Audio / Gemini Live STT / Whisper ]   |
             |                                                       |
             |<---- InterimText(session_id, "Hola") ---------------- | (Streaming en vivo)
             |<---- InterimText(session_id, "Hola, estamos") ------- | (Ampliación)
             |<---- InterimText(session_id, "Hola, estamos viendo")- | (Corrección retroactiva)
             |                                                       |
             | [ Usuario finaliza dictado o silencio VAD ]           |
             |                                                       |
             |<---- SessionFinished(session_id, raw, processed) ---- | (Texto definitivo)
             |                                                       |
             v                                                       v
```

### Características Clave del Protocolo:
1. **Naturaleza Acumulativa (Retroactiva):**
   - Gemini Live STT no genera un flujo puramente incremental de palabras, sino una transcripción que se reevalúa y ajusta en contexto a medida que el modelo recibe más audio.
   - La señal D-Bus `InterimText(session_id, interim_text)` transmitirá en cada tick el **buffer completo acumulado**, permitiendo a Oneship reemplazar el contenido provisional de la caja de texto sin calcular diferencias complejas.
2. **Supresión Automática del Portapapeles:**
   - Al tratarse de una sesión reservada (`active_dbus_session_id`), OpenDictate omite por completo `wl-copy` y `wtype`, evitando ensuciar el portapapeles del sistema del usuario y previniendo conflictos de foco.
3. **Manejo Limpio de Cancelación:**
   - Si el usuario cancela la grabación, OpenDictate emite `InterimText(session_id, "")` seguido de `SessionCancelled(session_id)` para que el cliente limpie la caja de texto o restaure el contenido previo.

---

## 5. Implementación Concreta en el Código

### A. Modificaciones en OpenDictate (`opendictate-daemon.py`)
- En `_on_live_interim_text(self, interim: str)`:
  Emitir inmediatamente `self.dbus_service.emit_interim_text(self.active_dbus_session_id, display)`.
- En `_on_live_final_text(self, final_text: str)`:
  Emitir `self.dbus_service.emit_interim_text(self.active_dbus_session_id, self.confirmed_text)`.
- En `_streaming_transcriber_loop` (Whisper local):
  Emitir `self.dbus_service.emit_interim_text(self.active_dbus_session_id, self.confirmed_text)` tras cada segmento procesado.
- En `_llm_clean_loop` (Limpieza IA por streaming):
  Emitir `self.dbus_service.emit_interim_text(self.active_dbus_session_id, chunk)`.

### B. Integración en Oneship (Tauri / Frontend Vue)
- **Rust Backend (`src-tauri/src/kopeng/opendictate.rs`):**
  Extender el listener de `gdbus monitor` para capturar la señal `InterimText` y reenviarla como evento Tauri:
  `opendictate_interim_text` con carga `{ session_id, text }`.
- **Frontend Vue (`FloatingChatOverlay.vue` / componentes con entrada de texto):**
  - Conectar el botón de micrófono a `reserve_voice_capture` e iniciar la escucha de `opendictate_interim_text`.
  - Vincular el texto recibido directamente a la variable reactiva (`v-model="inputText"`).
  - Al recibir `opendictate_session_finished`, consolidar el texto final y dejar el foco en el botón de envío o activar el envío automático.

---

## 6. Opciones para Aprobación del Usuario

1. **Aprobar propuesta completa:** Implementar tanto la optimización de latencias en `execute_paste` como la emisión continua de `InterimText` en el demonio de OpenDictate.
2. **Priorizar únicamente el Streaming D-Bus:** Enfocarse exclusivamente en la emisión en tiempo real de `InterimText` para las sesiones reservadas.
3. **Solo corregir el pegado tradicional por teclado:** Ajustar exclusivamente los retardos y el comportamiento de `wtype`/`wl-copy` en `execute_paste`.
