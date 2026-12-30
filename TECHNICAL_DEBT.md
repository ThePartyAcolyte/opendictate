# Technical Debt & Known Limitations (ARCHIVED)

> [!NOTE]
> **This document has been archived and migrated.**
> In accordance with the Wang-Kapawu Database-First governance protocol, active technical debt tracking and architectural bottlenecks for OpenDictate are managed directly within the SQLite Knowledge Graph via the `record_technical_debt` MCP tool.

## Migration Mapping

| Legacy ID | SQLite Ledger ID | Category | Severity | Title |
|---|---|---|---|---|
| `TD-001` | `12` | maintainability | low | Dynamic Language Hot-Reload in GNOME Shell Context Menu |
| `TD-002` | `13` | architectural | low | Conectar `parse_verbal_punctuation` al pipeline de transcripción |
| `TD-003` | `14` | architectural | medium | Finalización del Roadmap e Integración UI para Comandos de Voz y Calibración AEC |

To inspect or manage active technical debt, query the project ledger using the `record_technical_debt` MCP tool (`action: "list"`).
