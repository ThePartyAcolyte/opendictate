# Propuesta Técnica: Protección de Grabaciones Activas ante Llamadas D-Bus (`ReserveCaptureSession`)

## 1. Diagnóstico del Problema

Actualmente en `opendictate-daemon.py`, el método `_dbus_reserve_capture_session` (líneas 442-451) contiene una rutina de desalojo agresivo:

```python
if self.state in ["RECORDING", "PAUSED"] and self.active_dbus_session_id and self.active_dbus_session_id != session_id:
    old_active = self.active_dbus_session_id
    logging.info(f"Aborting audio capture of evicted session '{old_active}' for new reservation '{session_id}'")
    self.dbus_service.emit_session_cancelled(old_active)
    self.audio.stop_recording()
    self.active_dbus_session_id = None
    self.state = "IDLE"
    self.media.resume_media()
```

### Impacto en la Experiencia de Usuario
Cuando el usuario está dictando activamente (bien sea mediante el atajo global `Super+D` o en otra aplicación) y simultáneamente enfoca o interactúa con una ventana cliente (como Oneship) que invoca `ReserveCaptureSession`:
- OpenDictate invoca `self.audio.stop_recording()` y descarta el audio en curso.
- La frase pronunciada por el usuario se pierde por completo.
- El foco de captura es secuestrado indebidamente por la nueva reserva entrante.

---

## 2. Solución Propuesta

### A. Protección Absoluta en Estados Activos (`opendictate-daemon.py`)
Modificar `_dbus_reserve_capture_session` para verificar el estado del orquestador antes de cualquier modificación:
- Si el estado actual es activo: `self.state in ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING"]`:
  - **Prohibición total de abortar:** Nunca llamar a `self.audio.stop_recording()`.
  - **No alterar el estado:** No modificar `self.active_dbus_session_id` ni sobreescribir `self.reserved_dbus_session`.
  - **Rechazo seguro:** Registrar un warning en el log del demonio y retornar inmediatamente `""` (string vacío).
  - Al retornar `""`, se respeta la firma de retorno D-Bus `(s)` sin romper clientes existentes, permitiendo a la aplicación cliente detectar de forma trivial que la reserva no pudo ser concedida (`if (!session_id || session_id.length === 0)`).

### B. Mantenimiento del Desalojo en Reposo (`IDLE`)
Si OpenDictate se encuentra en estado `IDLE`:
- Si existe una reserva armada (`self.reserved_dbus_session`) en la que el usuario aún no ha comenzado a hablar:
  - Se permite el reemplazo limpio (`old_sid != session_id`), emitiendo `SessionCancelled(old_sid)` y `SessionReservationReleased(old_sid)` para la sesión anterior.
  - Se arma la nueva reserva y se emite `SessionReserved(session_id, app_name, accent_color)`.
  - Retorna el `session_id` concedido.

### C. Reflejo Fiel en Telemetría (`GetStatus()`)
En `_dbus_get_status()`:
- Incorporar el campo booleano `"is_busy"`:
  ```python
  "is_busy": self.state in ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING"]
  ```
- Permitir a los clientes consultar si el micrófono está ocupado previo o posterior a cualquier operación.

### D. Actualización de Documentación de Contrato API
Actualizar `docs/DBUS_API_CONTRACT.md` e `docs/IPC_PROTOCOL_SPECIFICATION.md` para documentar explícitamente:
- Comportamiento ante micrófono ocupado (retorno de `""`).
- Campo `"is_busy"` en el payload JSON de `GetStatus()`.

---

## 3. Plan de Pruebas y Verificación
1. **Prueba unitaria en `tests/test_dbus_integration.py`:**
   - Probar que `ReserveCaptureSession` retorna `""` y no altera nada cuando `state == "RECORDING"` o `"TRANSCRIBING"`.
   - Probar que `ReserveCaptureSession` reemplaza exitosamente reservas previas cuando `state == "IDLE"`.
2. **Suite completa de pruebas:** Ejecutar `unittest discover tests/`.
3. **Despliegue local:** Ejecutar `./install.sh` y verificar con `opendictate --status` y llamadas de prueba vía CLI.
