"""JSON bridge between the app and the Tauri manager window.

The Tauri manager (``ui/``) is a child process of the app. It writes one JSON
request per line on its stdout (``{"id", "method", "params"}``) and reads one
JSON message per line on its stdin: a response (``{"id", "result"}`` or
``{"id", "error"}``) or an event (``{"event"}``). Events name what changed and
carry no data: ``focus`` and ``target`` (raise the window, open the queued
item), ``state`` (expansion, health or the last expansion; ask ``app.info``)
and ``library`` (the library was replaced or read again; list again). Only
``receipt`` carries data: its ``text`` goes on the status line, sent instead of
a tray toast while the window has the focus. The manager never touches
``snippets.json`` itself: every change goes through the app's own save path,
so backups, quarantine, shadowed statics and rollback hold exactly as they do
for the classic Tk manager.

Requests run on the GUI thread (``GuiThread.call``), serialized with the Tk
manager and every other handler that mutates the library.
"""

import copy
import hashlib
import itertools
import json
import os
import subprocess
import sys
import threading
import uuid
from datetime import datetime

import health_support
import hotkey_support
import i18n
import manager_actions
import time_format
import ui_theme
from dynamic_registry import effective_trigger, reference_entries_by_category, validate_rename
from form_editor_dialog import FormEditorController, type_label
from form_support import DEFAULT_DATE_FORMAT, FIELD_TYPES, FormValidationError, compile_form
from preview_dialog import build_preview_model
from preview_support import resolve_preview
from runtime_support import NOTIFICATION_KIND_LABELS, notification_stamp
from builtin_tokens import ConditionError
from editor_session import (
    CHANGED,
    GONE,
    UNCHANGED,
    mapping_draft_problem,
    mapping_type_key,
    mapping_type_problem,
    static_draft_problem,
    static_trigger_problem,
)
from group_dialog import (
    APPLICATION_LABELS,
    TERMINATOR_LABELS,
    WINDOWS_POLICY_NOTE,
    GroupDefinitionError,
    GroupDialogController,
    build_group_definition,
    normalize_group_icon,
)
from group_policy import get_static_item_metadata, normalize_group
from i18n import N_, _
from backup_support import backup_time
from library_metadata import MetadataReadOnlyError, mapping_item_metadata, static_item_metadata
from mapping_migration import has_legacy_mappings
from manager_actions import TriggerCollisionError
from manager_view_support import (
    FILTER_ALL,
    FILTER_DISABLED,
    FILTER_FAVORITES,
    FILTER_PROBLEMS,
    FILTER_RECENT,
    UNGROUPED_FILTER,
    filter_manager_rows,
    manager_row_preview,
    normalize_manager_window,
    search_manager_rows,
)
from rich_text_support import (
    build_rich_text_payload,
    extract_plain_text,
    is_rich_text_payload,
    normalize_style_spans,
)
from snippet_utils import build_saveable_snippets, get_dynamic_prefixes, mapping_types
from variable_support import classify_variable, has_form_variables, has_key_tokens
from workflow_support import static_usage_id, valid_timestamp

MANAGER_EXE_NAME = "sniptype-manager.exe" if sys.platform == "win32" else "sniptype-manager"
DENSITY_CHOICES = ("compact", "comfortable", "touch")
PREVIEW_LIMIT = 160
LIST_FILTERS = (FILTER_ALL, FILTER_FAVORITES, FILTER_RECENT, FILTER_DISABLED, FILTER_PROBLEMS)
# The group selector value for items in no group; real group ids are UUIDs.
UNGROUPED = "__ungrouped__"
# The dynamic snippet sections, in the order the classic tab shows them.
DYNAMIC_CATEGORIES = {
    "datetime": N_("Data e Hora"),
    "economy": N_("Indicadores Econômicos (Banco Central)"),
    "stock": N_("Ações (B3 e US)"),
    "whatsapp": "WhatsApp",  # i18n: not ui
}


def _read_only_message():
    return _("Os metadados da biblioteca são somente leitura nesta versão; favoritos, grupos e formulários não "
             "podem ser alterados.")


def _spans(value):
    """The style spans of a stored value, as the editor draws them; none for plain text."""
    if not is_rich_text_payload(value):
        return []
    return normalize_style_spans(value.get("spans"), len(value["text"]))


def revision(value):
    """A short fingerprint of a stored value, or None when nothing is stored.

    The editor keeps the revision it opened; a save or a check compares it
    with the library now, so a value changed behind the window is never
    overwritten without the person knowing.
    """
    if value is None:
        return None
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(encoded).hexdigest()[:16]


def _stale_check(current, base, name, confirmed, *, gone_message, changed_message):
    """The confirmation a save over a changed or deleted item needs first, or None.

    ``current`` is the revision stored under the draft's item now, ``base``
    the one the editor opened; without a ``base`` (a new draft, an old
    client) there is nothing to compare.
    """
    if base is None or "stale" in confirmed or current == base:
        return None
    return {
        "status": "confirm",
        "check": "stale",
        "title": _("A biblioteca mudou"),
        "message": (gone_message if current is None else changed_message).format(name=name),
        "action": _("Salvar mesmo assim"),
    }


def _edited_value(text, spans, existing):
    """The value an editor's text and spans store.

    ``spans`` None is a plain-text client: it may not overwrite a formatted
    value, whose formatting it cannot see.
    """
    if not isinstance(text, str):
        raise BridgeError("bad_params", "text must be a string")
    if spans is None:
        if is_rich_text_payload(existing):
            raise BridgeError("rich", _("Este texto tem formatação; salve-o pelo editor com formatação."))
        return text
    if not isinstance(spans, list):
        raise BridgeError("bad_params", "spans must be a list")
    return build_rich_text_payload(text, spans)


class BridgeError(Exception):
    """A request the bridge refuses; ``message`` is shown to the person."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class ManagerBridge:
    """Answer manager requests against a live ``Sniptype``. GUI thread only."""

    def __init__(self, app, *, version, channel, release_tag=None):
        self.app = app
        self.version = version
        self.channel = channel
        self.release_tag = release_tag
        self._undo = {}
        self._undo_ids = itertools.count(1)
        self.methods = {
            "app.info": self.app_info,
            "app.openDataFolder": self.open_data_folder,
            "app.takeTarget": self.take_target,
            "app.toggleEnabled": self.toggle_enabled,
            "app.editLast": self.edit_last,
            "hotkeys.capture": self.hotkeys_capture,
            "hotkeys.save": self.hotkeys_save,
            "hotkeys.recording": self.hotkeys_recording,
            "window.focus": self.window_focus,
            "health.run": self.health_run,
            "health.dismiss": self.health_dismiss,
            "library.list": self.library_list,
            "snippet.get": self.snippet_get,
            "snippet.save": self.snippet_save,
            "snippet.delete": self.snippet_delete,
            "snippet.undoDelete": self.snippet_undo_delete,
            "snippet.duplicate": self.snippet_duplicate,
            "snippet.rename": self.snippet_rename,
            "snippet.setFavorite": self.snippet_set_favorite,
            "snippet.setGroup": self.snippet_set_group,
            "groups.list": self.groups_list,
            "group.form": self.group_form,
            "group.save": self.group_save,
            "group.delete": self.group_delete,
            "group.undoDelete": self.group_undo_delete,
            "backups.list": self.backups_list,
            "backup.create": self.backup_create,
            "backup.preview": self.backup_preview,
            "backup.restore": self.backup_restore,
            "library.exportText": self.library_export_text,
            "library.importPreview": self.library_import_preview,
            "library.import": self.library_import,
            "dynamics.list": self.dynamics_list,
            "dynamic.setEnabled": self.dynamic_set_enabled,
            "dynamic.rename": self.dynamic_rename,
            "form.get": self.form_get,
            "form.save": self.form_save,
            "form.validate": self.form_validate,
            "preview.get": self.preview_get,
            "switcher.search": self.switcher_search,
            "draft.check": self.draft_check,
            "variables.list": self.variables_list,
            "mapping.types": self.mapping_types,
            "mapping.list": self.mapping_list,
            "mapping.get": self.mapping_get,
            "mapping.save": self.mapping_save,
            "mapping.delete": self.mapping_delete,
            "mapping.undoDelete": self.mapping_undo_delete,
            "mapping.setFavorite": self.mapping_set_favorite,
            "mapping.createType": self.mapping_create_type,
            "mapping.deleteType": self.mapping_delete_type,
            "settings.set": self.settings_set,
            "window.save": self.window_save,
            "data.openTransfer": self.data_open_transfer,
            "notifications.list": self.notifications_list,
        }

    def handle(self, message):
        """Return the response for one decoded request."""
        request_id = message.get("id") if isinstance(message, dict) else None
        method = self.methods.get(message.get("method")) if isinstance(message, dict) else None
        if method is None:
            return {"id": request_id, "error": {"code": "unknown_method",
                                                "message": f"unknown method: {message!r}"}}
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"id": request_id, "error": {"code": "bad_params", "message": "params must be an object"}}
        rows_before = getattr(self.app, "_manager_rows_revision", 0)
        try:
            result = method(**params)
        except BridgeError as error:
            return {"id": request_id, "error": {"code": error.code, "message": error.message}}
        except TypeError as error:
            # A malformed request from our own UI: say which, never crash the reader.
            return {"id": request_id, "error": {"code": "bad_params", "message": str(error)}}
        # A single edit can invalidate rows several times. Refresh chips once
        # after publication, without a library replacement that clears Undo.
        if getattr(self.app, "_manager_rows_revision", 0) != rows_before:
            self.app._push_manager_event("variables")
        return {"id": request_id, "result": result}

    # -- app ---------------------------------------------------------------

    def app_info(self):
        app = self.app
        state = app._expansion_state()
        return {
            "version": self.version,
            "channel": self.channel,
            "releaseTag": self.release_tag,
            "language": i18n.language(),
            "languages": dict(i18n.LANGUAGES),
            "appearance": ui_theme.normalize_preference(app.settings.get("appearance")),
            "density": app.settings.get("density") if app.settings.get("density") in DENSITY_CHOICES
            else "compact",
            "terminatorMode": bool(app.terminator_mode),
            "legacyMappings": has_legacy_mappings(app.snippets),
            "dataDir": str(app.data_dir),
            "expansion": {"state": state, "label": health_support.expansion_label(state)},
            "lastExpansion": app._last_expansion_text(),
            "hotkeys": self._hotkeys(),
            "window": normalize_manager_window(app.settings.get("manager_window")),
            "transfers": self._transfers(),
            "canEditLast": app._manager_target(app.workflow_state.last_successful_item) is not None
            if app.workflow_state.last_successful_item is not None else False,
            "issues": [
                {"id": issue.id, "severity": issue.severity, "title": issue.title, "body": issue.body,
                 "action": issue.action_id, "actionLabel": issue.action_label,
                 "dismissible": issue.dismissible}
                for issue in app._manager_issues()
            ],
        }

    def open_data_folder(self):
        self.app.open_data_folder()
        return None

    def toggle_enabled(self):
        """Pausar or Retomar from the window: the receipt comes back for its status line.

        A failed capture cannot be resumed; the app says so in the tray and
        ``receipt`` is None.
        """
        receipt = self.app.toggle_enabled(self.app.icon, None, in_manager=True, announce=False)
        return {"receipt": receipt}

    def edit_last(self):
        """Editar o último item: the app sends ``target`` back once it has it queued."""
        if self.app.workflow_state.last_successful_item is None:
            raise BridgeError("not_found", "nothing has been expanded yet")
        self.app.edit_last_snippet()
        return None

    # Recovery actions that open a page of this window instead of doing something.
    _HEALTH_PAGES = {health_support.OPEN_BACKUPS: "backups", health_support.OPEN_DYNAMIC: "dinamicos"}

    def health_run(self, action):
        """Run an issue's one recovery action. ``page`` names a page to show; ``receipt``, what changed."""
        app = self.app
        if action in self._HEALTH_PAGES:
            return {"page": self._HEALTH_PAGES[action], "receipt": None}
        if action == health_support.RESUME:
            # Retomar only resumes: a hotkey may have resumed already, and toggling would pause again.
            receipt = None if app.enabled else self.toggle_enabled()["receipt"]
            return {"page": None, "receipt": receipt}
        if action == health_support.OPEN_FOLDER:
            app.open_data_folder()
        elif action == health_support.OPEN_LOG:
            app.open_log()
        elif action == health_support.RETRY_SYNC:
            app.retry_sync()
        else:
            raise BridgeError("bad_params", f"unknown health action: {action!r}")
        return {"page": None, "receipt": None}

    def health_dismiss(self, id):
        """Hide an info issue for the rest of the session; warnings and errors stay."""
        issue = next((issue for issue in self.app._manager_issues() if issue.id == id), None)
        if issue is None:
            raise BridgeError("not_found", f"no open issue {id!r}")
        if not issue.dismissible:
            raise BridgeError("bad_params", f"issue {id!r} cannot be dismissed")
        self.app._dismiss_health(id)
        return None

    # Why normalize_hotkeys refused a binding, in words the window can show.
    _HOTKEY_PROBLEMS = (
        ("duplicates ", N_("Já é o atalho de {action}.")),
        ("modifier-only", N_("Inclua uma tecla além de Ctrl, Alt, Shift ou Win.")),
        ("printable keys require a modifier", N_("Uma letra ou um número precisa de Ctrl, Alt ou Win.")),
        ("Ctrl+Alt printable", N_("Ctrl+Alt com uma letra ou um número é o AltGr no Windows; use outra combinação.")),
    )

    def _hotkeys(self):
        """The three workflow hotkeys as Configurações shows them."""
        stored = self.app.settings.get("hotkeys")
        bindings, _invalid = hotkey_support.normalize_hotkeys(stored if isinstance(stored, dict) else {})
        return [{"action": action, "label": _(hotkey_support.ACTION_LABELS[action]), "binding": bindings[action],
                 "display": hotkey_support.display_hotkey(bindings[action])}
                for action in hotkey_support.ACTIONS]

    def hotkeys_capture(self, key, code="", ctrl=False, alt=False, shift=False, meta=False):
        """A key pressed in a hotkey field, as stored syntax: ``binding`` None to ignore it, ``""`` to clear."""
        binding = hotkey_support.dom_hotkey(key, code, ctrl=ctrl, alt=alt, shift=shift, meta=meta)
        return {"binding": binding, "display": hotkey_support.display_hotkey(binding) if binding else ""}

    def hotkeys_recording(self, active):
        """A hotkey field took or left the focus: while it has it, the global hotkeys only record."""
        self.app._hotkey_field_active = bool(active)
        if active:
            self.app.hotkey_router.reset()
        return None

    def window_focus(self, focused):
        """The window gained or lost the input focus (it asks again for what changed meanwhile)."""
        self.app._manager_window_focused = bool(focused)
        return None

    def hotkeys_save(self, bindings):
        """Validate and save all three hotkeys at once, as the classic dialog does."""
        if not isinstance(bindings, dict):
            raise BridgeError("bad_params", "bindings must be an object")
        _normalized, invalid = hotkey_support.normalize_hotkeys(bindings)
        for action in hotkey_support.ACTIONS:
            reason = invalid.get(action)
            if reason is None:
                continue
            message = _("Atalho inválido.")
            for prefix, text in self._HOTKEY_PROBLEMS:
                if reason.startswith(prefix):
                    other = reason[len("duplicates "):] if prefix == "duplicates " else None
                    message = _(text).format(action=_(hotkey_support.ACTION_LABELS.get(other, other or "")))
                    break
            return {"status": "invalid", "field": action, "message": message}
        if not self.app._save_hotkey_bindings(bindings):
            raise BridgeError("save_failed", _("Não foi possível salvar os atalhos."))
        return {"status": "saved", "hotkeys": self._hotkeys()}

    def take_target(self):
        """The item Editar o último item asked for (once), as ``{kind, key, container}``, or None."""
        page = getattr(self.app, "_pending_manager_page", None)
        self.app._pending_manager_page = None
        if page is not None:
            return {"kind": "page", "key": page, "container": None}
        target = self.app._pending_manager_target
        self.app._pending_manager_target = None
        if target is None:
            return None
        return {"kind": target.kind, "key": target.key, "container": target.container}

    # -- library -----------------------------------------------------------

    def _stored(self, trigger):
        """The persisted static value under ``trigger``, shadowed ones included, or None."""
        value = self.app._manager_static_projection().get(trigger)
        return None if callable(value) else value

    def library_list(self, filter=FILTER_ALL, group=None):
        """Static rows, narrowed to one group (or ``UNGROUPED``) and then by ``filter``.

        ``total`` counts every static snippet, so the list can say what a view
        hides. Recentes keeps the order of use; every other view, library order.
        """
        if filter not in LIST_FILTERS:
            raise BridgeError("bad_params", f"unsupported filter {filter!r}")
        projection = self.app._manager_static_projection()
        rows = [row for row in self.app._manager_rows() if row.kind == "static"]
        total = len(rows)
        if group == UNGROUPED:
            rows = filter_manager_rows(rows, UNGROUPED_FILTER)
        elif group:
            rows = filter_manager_rows(rows, "group", group_id=group)
        rows = filter_manager_rows(rows, filter, workflow_state=self.app.workflow_state)
        runtime = self.app.snippets
        prefixes = self.app.trigger_index["dynamic_prefixes"]
        metadata = self.app.library_metadata
        usage = self.app.workflow_state.static_usage()
        items = []
        for row in rows:
            value = projection.get(row.stored_trigger)
            text = extract_plain_text(value)
            item = get_static_item_metadata(metadata, row.stored_trigger)
            created = item.get("created_at")
            form = item.get("form")
            items.append({
                "trigger": row.stored_trigger,
                "effectiveTrigger": row.effective_trigger,
                "groupId": row.group_id,
                "group": row.group_label if row.group_id else None,
                "favorite": row.favorite,
                "enabled": row.enabled,
                "shadowed": row.shadowed,
                "rich": is_rich_text_payload(value),
                "keys": has_key_tokens(text),
                "form": (isinstance(form, dict) and bool(form.get("fields")))
                        or has_form_variables(text, runtime, prefixes),
                "preview": " ".join(text.split())[:PREVIEW_LIMIT],
                "sortText": text,
                "createdAt": created if valid_timestamp(created) else None,
                "lastUsed": usage.get(static_usage_id(row.stored_trigger, item)),
            })
        return {"items": items, "total": total}

    def _row(self, kind, name, container=None):
        """The manager row of one item, for metadata a filtered list may not hold."""
        return next((row for row in self.app._manager_rows()
                     if row.kind == kind and row.stored_trigger == name and row.container == container), None)

    def snippet_get(self, trigger):
        value = self._stored(trigger)
        row = self._row("static", trigger)
        if value is None or row is None:
            raise BridgeError("missing", _("O snippet {name} não existe mais.").format(name=trigger))
        return {"trigger": trigger, "text": extract_plain_text(value), "rich": is_rich_text_payload(value),
                "spans": _spans(value), "effectiveTrigger": row.effective_trigger, "favorite": row.favorite,
                "groupId": row.group_id, "revision": revision(value)}

    # Kinds as the switcher names them (the classic switcher's words).
    _SWITCHER_KINDS = {"static": N_("Texto"), "mapping": N_("Mapeamento"), "dynamic": N_("Ação dinâmica")}
    SWITCHER_LIMIT = 50

    def switcher_search(self, query=""):
        """Ctrl+K: every kind of item ranked for ``query``, as the classic switcher ranks them."""
        app = self.app
        projection = app._manager_static_projection()
        rows = search_manager_rows(app._manager_rows(), query if isinstance(query, str) else "", projection)
        return [{
            "kind": row.ref.kind, "key": row.ref.key, "container": row.ref.container,
            "label": _(self._SWITCHER_KINDS[row.ref.kind]), "trigger": row.effective_trigger,
            "preview": " ".join(manager_row_preview(row, projection).split())[:120],
        } for row in rows[:self.SWITCHER_LIMIT]]

    def draft_check(self, kind, key, base, container=None):
        """What the library now holds under an open draft's item: ``unchanged``, ``changed`` or ``gone``.

        The rule is :meth:`editor_session.EditorSession.reconcile`'s, on
        revisions: the window decides only how to ask.
        """
        if kind == "static":
            current = revision(self._stored(key))
        elif kind == "mapping":
            self._type(container)
            current = revision(self._mapping_value(container, key))
        else:
            raise BridgeError("bad_params", f"unknown draft kind: {kind!r}")
        status = GONE if current is None else UNCHANGED if current == base else CHANGED
        return {"status": status, "revision": current}

    def snippet_save(self, trigger, text, original=None, confirmed=(), spans=None, base=None, *,
                     groupId=manager_actions.KEEP, favorite=manager_actions.KEEP, fields=manager_actions.KEEP):
        """Save a static snippet: its text and, from the formatting editor, its style spans.

        Answers ``{"status": "saved"}``, or ``{"status": "confirm", "check", ...}``
        when the person has to accept a replacement or trigger warnings first;
        the UI repeats the request with that check in ``confirmed``. Text whose
        spans are all gone is stored plain again, as the classic editor does.
        ``base`` is the revision the editor opened ``original`` at: a save over
        a version changed or deleted since asks first (``stale``).
        Any supplied group, favorite or form changes commit with the text.
        """
        app = self.app
        trigger = trigger.strip() if isinstance(trigger, str) else ""
        if not isinstance(text, str):
            raise BridgeError("bad_params", "text must be a string")
        problem = static_draft_problem(trigger, text)
        if problem:
            raise BridgeError("invalid", _(problem))

        existing = self._stored(trigger)
        value = _edited_value(text, spans, existing)
        if original is not None:
            stale = _stale_check(
                revision(self._stored(original)), base, original, confirmed,
                gone_message=_("O snippet {name} foi excluído depois que você o abriu. Salvar cria de novo "
                               "com o rascunho."),
                changed_message=_("O snippet {name} foi alterado depois que você o abriu. Salvar troca a "
                                  "versão nova pelo rascunho."))
            if stale:
                return stale
        if existing is not None and trigger != original and "replace" not in confirmed:
            message = _("O snippet {name} já existe. Salvar troca o texto dele pelo que está no "
                        "editor.").format(name=trigger)
            metadata_changes = (
                (groupId, _("A seleção de grupo do rascunho também será aplicada.")),
                (favorite, _("A marcação de favorito do rascunho também será aplicada.")),
                (fields, _("O formulário do rascunho também substituirá o formulário salvo.")),
            )
            details = " ".join(detail for value, detail in metadata_changes if value is not manager_actions.KEEP)
            return {
                "status": "confirm",
                "check": "replace",
                "title": _("Substituir snippet"),
                "message": f"{message}\n\n{details}" if details else message,
                "action": _("Substituir"),
            }
        if groupId is not manager_actions.KEEP and groupId is not None:
            if not isinstance(groupId, str):
                raise BridgeError("bad_params", "groupId must be a string or null")
            self._group(groupId)
        if favorite is not manager_actions.KEEP and not isinstance(favorite, bool):
            raise BridgeError("bad_params", "favorite must be a boolean")
        form = self._validated_draft_form(fields, text) if fields is not manager_actions.KEEP else fields
        before = app.library_metadata
        try:
            metadata = manager_actions.prepare_static_save(
                app._manager_static_projection(), before, trigger, value, group=groupId,
                favorite=favorite, form=form, dynamic_triggers=app._manager_dynamic_triggers(),
            )
        except TriggerCollisionError as error:
            raise BridgeError("collision", _("O trigger efetivo {trigger} já é usado por outro snippet.").format(
                trigger=error.trigger)) from error
        except MetadataReadOnlyError as error:
            raise BridgeError("read_only", _read_only_message()) from error
        old_group = get_static_item_metadata(before, trigger).get("group_id")
        if (trigger not in app.snippets or callable(app.snippets[trigger])
                or get_static_item_metadata(metadata, trigger).get("group_id") != old_group):
            warnings = app._validate_trigger_warnings(trigger, metadata=metadata)
            if warnings and "warnings" not in confirmed:
                return {
                    "status": "confirm",
                    "check": "warnings",
                    "title": _("Confirmar trigger"),
                    "message": _("Avisos sobre este trigger:\n\n• {warnings}").format(
                        warnings="\n• ".join(warnings)),
                    "action": _("Salvar mesmo assim"),
                }
        if existing == value and metadata == before:
            return {"status": "saved", "trigger": trigger, "revision": revision(existing)}
        if not app.save_static_snippet(trigger, value, metadata=metadata):
            raise BridgeError("save_failed", _(
                "Não foi possível gravar snippets.json, então nada foi salvo. O rascunho continua no "
                "editor; verifique os logs e tente de novo."))
        return {"status": "saved", "trigger": trigger, "revision": revision(self._stored(trigger))}

    def snippet_delete(self, trigger):
        """Delete a static snippet; the answer carries the token Desfazer sends back."""
        app = self.app
        value = copy.deepcopy(self._stored(trigger))
        provider = app.snippets.get(trigger) if trigger in app.shadowed_static_snippets else None
        item_metadata = static_item_metadata(app.library_metadata, trigger)
        outcome = app._delete_static_snippet(trigger, include_shadowed=True)
        if outcome == "dynamic":
            raise BridgeError("dynamic", _("'{trigger}' é um snippet dinâmico. Gerencie-o em Ações "
                                           "dinâmicas.").format(trigger=trigger))
        if outcome == "missing":
            raise BridgeError("missing", _("O snippet {name} não existe mais.").format(name=trigger))
        if outcome == "error":
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs; a "
                                               "exclusão pode não ter sido salva."))
        return {"undoToken": self._remember_undo("static", (trigger, value, provider, item_metadata))}

    def snippet_undo_delete(self, token):
        """Restore the snippet the last delete removed, with its metadata."""
        app = self.app
        trigger, value, provider, item_metadata = self._take_undo("static", token)
        try:
            if provider is not None and app.snippets.get(trigger) is not provider:
                raise ValueError(_("A ação dinâmica mudou desde a exclusão do snippet."))
            projection = app._manager_static_projection()
            dynamic_triggers = app._manager_dynamic_triggers()
            if provider is not None:
                projection.pop(trigger, None)
                dynamic_triggers = dynamic_triggers - {trigger}
            restored = manager_actions.restore_static(
                projection, app.library_metadata, trigger, value, item_metadata,
                dynamic_triggers=dynamic_triggers,
            )
        except (KeyError, ValueError, MetadataReadOnlyError) as error:
            app.logger.warning(f"Manager bridge restore failed: {error}")
            raise BridgeError("undo_failed", _("Não foi possível restaurar {trigger}: {error}").format(
                trigger=trigger, error=error)) from error
        if not app._persist_manager_static_action(restored):
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs."))
        return {"trigger": trigger}

    def _commit(self, build, *, mappings=False):
        """Run one ``manager_actions`` transaction and persist it, as the Tk handlers do.

        ``build`` returns the ``ActionResult``; every refusal or failed write
        becomes a ``BridgeError`` with the words the person sees.
        """
        app = self.app
        read_only = getattr(app.library_metadata, "read_only", False)
        try:
            result = build()
        except TriggerCollisionError as error:
            raise BridgeError("collision", _("O trigger efetivo {trigger} já é usado por outro snippet.").format(
                trigger=error.trigger)) from error
        except MetadataReadOnlyError as error:
            raise BridgeError("read_only", _read_only_message()) from error
        except (KeyError, ValueError) as error:
            app.logger.warning(f"Manager bridge action refused: {error}")
            raise BridgeError("refused", str(error)) from error
        persist = app._persist_manager_action if mappings else app._persist_manager_static_action
        if not persist(result):
            raise BridgeError("save_failed", _read_only_message() if read_only
                              else _("Não foi possível salvar a alteração."))
        return result

    def _static_trigger(self, trigger):
        """``trigger`` when it names a saved plain static snippet; a refusal otherwise."""
        value = self.app._manager_static_projection().get(trigger)
        if value is None:
            raise BridgeError("missing", _("O snippet {name} não existe mais.").format(name=trigger))
        if callable(value):
            raise BridgeError("dynamic", _("'{trigger}' é um snippet dinâmico. Gerencie-o em Ações "
                                           "dinâmicas.").format(trigger=trigger))
        return trigger

    def snippet_duplicate(self, trigger, destination):
        """Copy a snippet, formatting and metadata included: ``duplicated`` or ``invalid``."""
        app = self.app
        source = self._static_trigger(trigger)
        destination = destination.strip() if isinstance(destination, str) else ""
        problem = static_trigger_problem(app.snippets, destination)
        if problem:
            return {"status": "invalid", "message": problem}
        self._commit(lambda: manager_actions.duplicate_static(
            app._manager_static_projection(), app.library_metadata, source, destination,
            dynamic_triggers=app._manager_dynamic_triggers(),
        ))
        return {"status": "duplicated", "trigger": destination}

    def snippet_rename(self, trigger, destination, confirmed=()):
        """Rename a snippet with its metadata: ``renamed``, ``invalid`` or ``confirm`` (trigger warnings)."""
        app = self.app
        source = self._static_trigger(trigger)
        destination = destination.strip() if isinstance(destination, str) else ""
        problem = static_trigger_problem(app.snippets, destination, source)
        if problem:
            return {"status": "invalid", "message": problem}
        if destination == source:
            return {"status": "renamed", "trigger": source}
        warnings = app._validate_trigger_warnings(destination)
        if warnings and "warnings" not in confirmed:
            return {
                "status": "confirm",
                "check": "warnings",
                "title": _("Confirmar trigger"),
                "message": _("Avisos sobre este trigger:\n\n• {warnings}").format(warnings="\n• ".join(warnings)),
                "action": _("Renomear mesmo assim"),
            }
        self._commit(lambda: manager_actions.rename_static(
            app._manager_static_projection(), app.library_metadata, source, destination,
            dynamic_triggers=app._manager_dynamic_triggers(),
        ))
        return {"status": "renamed", "trigger": destination}

    def snippet_set_favorite(self, trigger, favorite):
        app = self.app
        source = self._static_trigger(trigger)
        self._commit(lambda: manager_actions.toggle_favorite(
            app._manager_static_projection(), app.library_metadata, source, bool(favorite),
            dynamic_triggers=app._manager_dynamic_triggers(),
        ))
        return {"trigger": source, "favorite": bool(favorite)}

    def snippet_set_group(self, trigger, group):
        """Put a snippet in group ``group``, or in no group when it is empty."""
        app = self.app
        source = self._static_trigger(trigger)
        if group:
            self._group(group)

        def build():
            if group:
                return manager_actions.assign_item(
                    app._manager_static_projection(), app.library_metadata, source, group,
                    dynamic_triggers=app._manager_dynamic_triggers(),
                )
            return manager_actions.unassign_item(
                app._manager_static_projection(), app.library_metadata, source,
                dynamic_triggers=app._manager_dynamic_triggers(),
            )

        self._commit(build)
        return {"trigger": source, "group": group or None}

    # -- groups ------------------------------------------------------------

    def _groups(self):
        metadata = self.app.library_metadata
        groups = metadata.get("groups", {}) if isinstance(metadata, dict) else {}
        return groups if isinstance(groups, dict) else {}

    def _group(self, group_id):
        definition = self._groups().get(group_id)
        if definition is None:
            raise BridgeError("missing_group", _("O grupo não existe mais."))
        return definition

    def groups_list(self):
        """Every group, in library order, and whether the library lets them change."""
        metadata = self.app.library_metadata
        listed = []
        for group_id, definition in self._groups().items():
            policy = normalize_group(group_id, definition)
            static_members, _mappings = manager_actions.group_members(metadata, group_id)
            listed.append({
                "id": str(group_id), "label": policy.label or _("Sem nome"), "prefix": policy.prefix,
                "enabled": policy.enabled, "count": len(static_members),
                "icon": normalize_group_icon(definition.get("icon")) if isinstance(definition, dict) else None,
            })
        return {"readOnly": bool(getattr(metadata, "read_only", False)), "groups": listed}

    def group_form(self, id=None):
        """The values the group dialog opens with, and the words of its choices."""
        values = GroupDialogController(self._group(id) if id else None).initial
        if not id:
            values["label"] = ""
        return {
            "values": values,
            "terminators": [{"value": value, "label": _(label)} for value, label in TERMINATOR_LABELS.items()],
            "applicationModes": [{"value": value, "label": _(label)} for value, label in APPLICATION_LABELS.items()],
            "windowsNote": _(WINDOWS_POLICY_NOTE),
        }

    def group_save(self, values, id=None):
        """Create (no ``id``) or update a group: ``saved`` with its id, or ``invalid`` with the field."""
        app = self.app
        if id:
            self._group(id)
        try:
            definition = build_group_definition(values)
        except GroupDefinitionError as error:
            return {"status": "invalid", "field": error.field or "label", "message": str(error)}
        group_id = id or str(uuid.uuid4())
        action = manager_actions.update_group if id else manager_actions.create_group
        try:
            self._commit(lambda: action(
                app._manager_static_projection(), app.library_metadata, group_id, definition,
                dynamic_triggers=app._manager_dynamic_triggers(),
            ))
        except BridgeError as error:
            if error.code != "collision":
                raise
            # Only a new prefix or a re-enabled group can make members collide.
            return {"status": "invalid", "field": "prefix", "message": error.message}
        return {"status": "saved", "id": group_id, "label": definition["label"]}

    def group_delete(self, id):
        """Delete a group; its snippets stay, in no group. The token brings both back."""
        app = self.app
        definition = copy.deepcopy(dict(self._group(id)))
        static_members, mapping_members = manager_actions.group_members(app.library_metadata, id)
        self._commit(lambda: manager_actions.delete_group(
            app._manager_static_projection(), app.library_metadata, id,
            dynamic_triggers=app._manager_dynamic_triggers(),
        ))
        token = self._remember_undo("group", (id, definition, static_members, mapping_members))
        return {"undoToken": token, "label": definition.get("label") or _("Sem nome")}

    def group_undo_delete(self, token):
        app = self.app
        group_id, definition, static_members, mapping_members = self._take_undo("group", token)
        try:
            self._commit(lambda: manager_actions.restore_group(
                app._manager_static_projection(), app.library_metadata, group_id, definition,
                static_items=static_members, mapping_items=mapping_members,
                dynamic_triggers=app._manager_dynamic_triggers(),
            ))
        except BridgeError as error:
            raise BridgeError(error.code, _("Não foi possível recriar o grupo {name}: {error}").format(
                name=definition.get("label") or _("Sem nome"), error=error.message)) from error
        return {"id": group_id}

    def _remember_undo(self, kind, entry):
        """Keep only the newest delete, as the Tk receipt does; return its token."""
        token = str(next(self._undo_ids))
        self._undo = {token: (kind, entry)}
        return token

    def _take_undo(self, kind, token):
        kept = self._undo.get(token)
        if kept is None or kept[0] != kind:
            raise BridgeError("undo_expired", _("Não há exclusão para desfazer."))
        del self._undo[token]
        return kept[1]

    # -- mappings ----------------------------------------------------------

    def _type(self, container):
        """The listed mapping type ``container``, or a refusal when the library no longer has it."""
        info = mapping_types(self.app.snippets).get(container)
        if info is None:
            raise BridgeError("missing_type", _("O tipo {type} não existe mais.").format(type=container))
        return info

    def _mapping_value(self, container, name):
        mapping = self.app.snippets.get(container)
        if not isinstance(mapping, dict) or name == "__prefix__":
            return None
        return mapping.get(name)

    def mapping_types(self):
        types = []
        for key, info in mapping_types(self.app.snippets).items():
            mapping = self.app.snippets.get(key)
            count = sum(1 for name in mapping if name and name != "__prefix__") if isinstance(mapping, dict) else 0
            types.append({"key": key, **info, "count": count})
        return types

    def mapping_list(self, type):
        self._type(type)
        items = []
        for row in self.app._manager_rows():
            if row.kind != "mapping" or row.container != type:
                continue
            preview = " ".join(manager_row_preview(row, self.app.snippets).split())
            items.append({
                "name": row.stored_trigger,
                "effectiveTrigger": row.effective_trigger,
                "favorite": row.favorite,
                "rich": is_rich_text_payload(self._mapping_value(type, row.stored_trigger)),
                "keys": has_key_tokens(extract_plain_text(self._mapping_value(type, row.stored_trigger))),
                "preview": preview[:PREVIEW_LIMIT],
            })
        return items

    def mapping_get(self, type, name):
        info = self._type(type)
        value = self._mapping_value(type, name)
        if value is None:
            raise BridgeError("missing", _("O item {name} não existe mais.").format(name=name))
        row = self._row("mapping", name, type)
        return {"type": type, "name": name, "text": extract_plain_text(value),
                "rich": is_rich_text_payload(value), "spans": _spans(value),
                "effectiveTrigger": info["prefix"] + name, "favorite": bool(row and row.favorite),
                "revision": revision(value)}

    def mapping_save(self, type, name, text, original=None, confirmed=(), formFrom=None, spans=None, base=None):
        """Save a mapping item; answers like :meth:`snippet_save`.

        ``formFrom`` names the item of the same type a Duplicar copy was made
        from; its form comes along on this first save.
        """
        info = self._type(type)
        name = name.strip() if isinstance(name, str) else ""
        if not isinstance(text, str):
            raise BridgeError("bad_params", "text must be a string")
        problem = mapping_draft_problem(name, text)
        if problem:
            raise BridgeError("invalid", _(problem))
        existing = self._mapping_value(type, name)
        value = _edited_value(text, spans, existing)
        if original is not None:
            stale = _stale_check(
                revision(self._mapping_value(type, original)), base, original, confirmed,
                gone_message=_("O item {name} foi excluído depois que você o abriu. Salvar cria de novo "
                               "com o rascunho."),
                changed_message=_("O item {name} foi alterado depois que você o abriu. Salvar troca a "
                                  "versão nova pelo rascunho."))
            if stale:
                return stale
        if existing is not None and name != original and "replace" not in confirmed:
            return {
                "status": "confirm",
                "check": "replace",
                "title": _("Substituir item"),
                "message": _("O item {name} de {type} já existe. Salvar troca o texto dele pelo que está no "
                             "editor.").format(name=name, type=info["label"]),
                "action": _("Substituir"),
            }
        metadata = self._copied_mapping_form(type, name, value, formFrom) if formFrom else None
        if (existing != value or metadata is not None) and not self.app.save_mapping_item(
                type, name, value, metadata=metadata):
            raise BridgeError("save_failed", _(
                "Não foi possível gravar snippets.json, então nada foi salvo. O rascunho continua no "
                "editor; verifique os logs e tente de novo."))
        return {"status": "saved", "type": type, "name": name,
                "revision": revision(self._mapping_value(type, name))}

    def _copied_mapping_form(self, type, name, value, source):
        """The metadata that gives ``name`` the form of ``source``, or None when it has none."""
        app = self.app
        form = app._mapping_form_metadata(type, source)
        if form is None:
            return None
        mapping = app.snippets.get(type)
        proposed = {**app.snippets, type: {**(mapping if isinstance(mapping, dict) else {}), name: value}}
        try:
            return manager_actions.set_mapping_form(
                proposed, app.library_metadata, type, name, form,
                dynamic_triggers=app._manager_dynamic_triggers(),
            ).metadata
        except (KeyError, ValueError, MetadataReadOnlyError) as error:
            raise BridgeError("form", _("O formulário copiado não serve para este texto: {error}").format(
                error=error)) from error

    def mapping_delete(self, type, name):
        """Delete one mapping item; the answer carries the token Desfazer sends back."""
        app = self.app
        self._type(type)
        value = copy.deepcopy(self._mapping_value(type, name))
        if value is None:
            raise BridgeError("missing", _("O item {name} não existe mais.").format(name=name))
        item_metadata = mapping_item_metadata(app.library_metadata, type, name)
        if not app.delete_mapping_item(type, name):
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs; a "
                                               "exclusão não foi salva."))
        return {"undoToken": self._remember_undo("mapping", (type, name, value, item_metadata))}

    def mapping_undo_delete(self, token):
        """Restore the item the last mapping delete removed, with its metadata."""
        app = self.app
        container, name, value, item_metadata = self._take_undo("mapping", token)
        try:
            restored = manager_actions.restore_mapping_item(
                app.snippets, app.library_metadata, container, name, value, item_metadata,
                dynamic_triggers=app._manager_dynamic_triggers(),
            )
        except (KeyError, ValueError, MetadataReadOnlyError) as error:
            app.logger.warning(f"Manager bridge mapping restore failed: {error}")
            raise BridgeError("undo_failed", _("Não foi possível restaurar {name}: {error}").format(
                name=name, error=error)) from error
        if not app._persist_manager_action(restored):
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs."))
        return {"type": container, "name": name}

    def mapping_set_favorite(self, type, name, favorite):
        app = self.app
        self._type(type)
        if self._mapping_value(type, name) is None:
            raise BridgeError("missing", _("O item {name} não existe mais.").format(name=name))
        self._commit(lambda: manager_actions.toggle_mapping_favorite(
            app.snippets, app.library_metadata, type, name, bool(favorite),
            dynamic_triggers=app._manager_dynamic_triggers(),
        ), mappings=True)
        return {"type": type, "name": name, "favorite": bool(favorite)}

    def mapping_create_type(self, name, prefix):
        """Create a custom mapping type: ``{"status": "created", "key"}`` or ``{"status": "invalid", ...}``."""
        app = self.app
        type_name = name.strip().lower() if isinstance(name, str) else ""
        prefix = prefix.strip().lower() if isinstance(prefix, str) else ""
        problem = mapping_type_problem(mapping_types(app.snippets), app.snippets, type_name, prefix)
        if problem:
            field, message = problem
            return {"status": "invalid", "field": field, "message": message}
        key = mapping_type_key(type_name)
        if not app.create_mapping_type(key, prefix):
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs; o tipo "
                                               "não foi criado."))
        return {"status": "created", "key": key}

    def mapping_delete_type(self, type):
        """Delete a custom mapping type with every item; the UI has the person type its name first."""
        info = self._type(type)
        if info["builtin"]:
            raise BridgeError("builtin", _("Não é possível excluir tipos padrão (CPF, CNPJ)."))
        if not self.app.delete_mapping_type(type):
            raise BridgeError("save_failed", _("Não foi possível gravar snippets.json. Verifique os logs; o tipo "
                                               "não foi excluído."))
        return {"type": type}

    # -- forms and preview -------------------------------------------------

    def _form_target(self, name, type=None):
        """``(stored value, saved form or None)`` of a static snippet, or of a mapping item when ``type`` is given."""
        app = self.app
        if type:
            self._type(type)
            value = self._mapping_value(type, name)
            if value is None:
                raise BridgeError("missing", _("O item {name} não existe mais.").format(name=name))
            return value, app._mapping_form_metadata(type, name)
        value = self._stored(name)
        if value is None:
            raise BridgeError("missing", _("O snippet {name} não existe mais.").format(name=name))
        return value, app._static_form_metadata(name)

    def form_get(self, name=None, type=None, text=None):
        """The fields the form dialog opens with.

        Without a saved form, the fields are the ones expansion already asks
        for (each ``%%variable%%`` that is not a snippet, a mapping or the
        clipboard), as plain text fields.
        """
        if name is None:
            if not isinstance(text, str):
                raise BridgeError("bad_params", "draft text must be a string")
            template, form = text, None
        else:
            value, form = self._form_target(name, type)
            template = extract_plain_text(value)
        variables = [field.name for field in compile_form(template, None, self.app.snippets).fields]
        if form is not None:
            fields = copy.deepcopy(form.get("fields", []))
        else:
            fields = [{"name": variable, "type": "text", "default": ""} for variable in variables]
        return {
            "saved": form is not None,
            "fields": fields,
            "variables": variables,
            "types": [{"value": field_type, "label": type_label(field_type)} for field_type in FIELD_TYPES],
            "dateFormat": DEFAULT_DATE_FORMAT,
            "readOnly": bool(getattr(self.app.library_metadata, "read_only", False)),
        }

    def form_validate(self, fields, text):
        """Validate draft fields and return their normalized values without saving the library."""
        if not isinstance(fields, list) or not isinstance(text, str):
            raise BridgeError("bad_params", "expected a field list and template text")
        controller = FormEditorController(fields, self.app.snippets, template=text)
        try:
            form = controller.save()
        except FormValidationError:
            return {"status": "invalid", "message": controller.error, "index": controller.invalid_index}
        return {"status": "valid", "fields": form["fields"]}

    def _validated_draft_form(self, fields, text):
        result = self.form_validate(fields, text)
        if result["status"] == "invalid":
            raise BridgeError("invalid", result["message"])
        return {"fields": result["fields"]}

    def form_save(self, name, fields, type=None):
        """Validate a form against the saved text and store it."""
        app = self.app
        value, _form = self._form_target(name, type)
        result = self.form_validate(fields, extract_plain_text(value))
        if result["status"] == "invalid":
            return result
        form = {"fields": result["fields"]}
        if type:
            self._commit(lambda: manager_actions.set_mapping_form(
                app.snippets, app.library_metadata, type, name, form,
                dynamic_triggers=app._manager_dynamic_triggers(),
            ), mappings=True)
        else:
            self._commit(lambda: manager_actions.set_form(
                app._manager_static_projection(), app.library_metadata, name, form,
                dynamic_triggers=app._manager_dynamic_triggers(),
            ))
        return {"status": "saved", "count": len(form["fields"])}

    def preview_get(self, name=None, type=None, text=None, fields=None):
        """What expanding would type, without the clipboard or a provider.

        ``text`` is the editor's plain draft; without it the saved value is
        previewed. The saved item's form fills its fields with their defaults;
        a draft whose fields no longer match it is previewed without the form.
        """
        value, form = self._form_target(name, type) if name else (None, None)
        notes = []
        if text is not None:
            if not isinstance(text, str):
                raise BridgeError("bad_params", "text must be a string")
            value = text
            if fields is not None:
                form = self._validated_draft_form(fields, text)
        try:
            result = resolve_preview(value, self.app.snippets, form)
        except ConditionError as error:
            raise BridgeError("invalid", str(error)) from error
        except FormValidationError as error:
            if text is None:
                raise BridgeError("form", _("O formulário não corresponde ao texto: {error}").format(
                    error=error)) from error
            result = resolve_preview(value, self.app.snippets, None)
            notes.append(_("Os campos do rascunho não batem com o formulário salvo; eles aparecem vazios."))
        model = build_preview_model(result)
        return {"text": model.text, "status": "\n".join(note for note in (model.status_text, *notes) if note)}

    def variables_list(self):
        """What the editor can insert as ``%%name%%``, by the name the resolver looks up.

        A name is listed only when ``classify_variable`` resolves it as its
        kind, so an entry the token would not reach (a static shadowed by a
        dynamic snippet, a disabled dynamic snippet) never shows up.
        """
        snippets = self.app.snippets
        prefixes = get_dynamic_prefixes(snippets)
        types = mapping_types(snippets)
        projection = self.app._manager_static_projection()
        statics, mappings = [], []
        for row in self.app._manager_rows():
            if row.kind == "static":
                name, kind, bucket = row.stored_trigger, "snippet_ref", statics
                detail = manager_row_preview(row, projection)
            elif row.kind == "mapping":
                name, kind, bucket = row.effective_trigger, "mapping_ref", mappings
                label = types.get(row.container, {}).get("label", row.container)
                detail = f"{label} · {manager_row_preview(row, snippets)}"
            else:
                continue
            if classify_variable(name, snippets, prefixes) == kind:
                bucket.append({"name": name, "detail": " ".join(detail.split())[:PREVIEW_LIMIT]})
        dynamics = [
            {"name": item["trigger"], "detail": item["description"]}
            for section in self.dynamics_list() for item in section["items"]
            if classify_variable(item["trigger"], snippets, prefixes) == "dynamic_ref"
        ]
        return {"snippets": statics, "dynamics": dynamics, "mappings": mappings}

    # -- dynamic snippets --------------------------------------------------

    def _dynamic_entry(self, key):
        entry = self.app.dynamic_registry.get(key)
        if not isinstance(entry, dict):
            raise BridgeError("missing", _("O snippet dinâmico {name} não existe mais.").format(name=key))
        return entry

    def dynamics_list(self):
        """Every registered dynamic snippet by section; ``key`` is the stable id the overrides use."""
        sections = []
        for category, entries in reference_entries_by_category(self.app.dynamic_registry).items():
            sections.append({
                "id": category,
                "label": _(DYNAMIC_CATEGORIES.get(category, category)),
                "items": [
                    {"key": key, "trigger": trigger, "description": _(description) if description else "",
                     "enabled": enabled}
                    for key, trigger, description, enabled in entries
                ],
            })
        return sections

    def dynamic_set_enabled(self, key, enabled, confirmed=()):
        """Turn one dynamic snippet on or off.

        Turning on a trigger a static snippet or a mapping item already uses
        answers ``confirm`` first; the shadowed value stays on disk.
        """
        app = self.app
        self._dynamic_entry(key)
        enabled = bool(enabled)
        if enabled and "shadow" not in confirmed:
            conflict = app._dynamic_shadow_conflict(key)
            if conflict is not None:
                title, message = conflict
                return {"status": "confirm", "check": "shadow", "title": title, "message": message,
                        "action": _("Ativar mesmo assim")}
        if not app._toggle_registry_entry(key, enabled, confirmed=True):
            raise BridgeError("save_failed", _("Falha ao salvar alteração do snippet dinâmico."))
        return {"status": "saved", "key": key, "enabled": enabled}

    def dynamic_rename(self, key, trigger, confirmed=()):
        """Give a dynamic snippet another trigger: ``renamed``, ``invalid`` or ``confirm`` (warnings)."""
        app = self.app
        entry = self._dynamic_entry(key)
        trigger = trigger.strip() if isinstance(trigger, str) else ""
        if trigger and trigger == effective_trigger(key, entry):
            return {"status": "renamed", "key": key, "trigger": trigger}
        errors, warnings = validate_rename(
            app.dynamic_registry, key, trigger,
            build_saveable_snippets(app.snippets, app.shadowed_static_snippets), app.library_metadata,
        )
        if errors:
            return {"status": "invalid", "message": "\n".join(errors)}
        if warnings and "warnings" not in confirmed:
            return {"status": "confirm", "check": "warnings", "title": _("Confirmar trigger"),
                    "message": "\n".join(warnings), "action": _("Renomear mesmo assim")}
        if not app._rename_registry_entry(key, trigger):
            raise BridgeError("save_failed", _("Falha ao salvar o novo nome do snippet dinâmico."))
        return {"status": "renamed", "key": key, "trigger": trigger}

    # -- backups, import and export -----------------------------------------

    def _backup_path(self, name):
        """The backup called ``name``; only a listed backup, so a name never reaches outside backups."""
        for backup in self.app.backup_summaries():
            if os.path.basename(backup["path"]) == name:
                return backup["path"]
        raise BridgeError("missing", _("O backup não existe mais."))

    def backups_list(self):
        """Every backup, newest first, as the Backups page lists it."""
        now = datetime.now()
        return [{
            "name": os.path.basename(backup["path"]),
            "when": time_format.stamp_with_age(backup["taken"], now),
            "texts": backup["texts"],
            "lists": backup["lists"],
            "size": backup["size"],
            "empty": backup["empty"],
        } for backup in self.app.backup_summaries()]

    def backup_create(self):
        created = self.app.backup_now()
        if not created:
            raise BridgeError("save_failed", _("Falha ao criar backup. Verifique os logs."))
        return {"name": os.path.basename(created)}

    def backup_preview(self, name):
        """What restoring a backup changes, for the question before it."""
        path = self._backup_path(name)
        counts, error = self.app.preview_restore(path)
        if error:
            raise BridgeError("invalid", error)
        return {"name": name, "when": time_format.stamp_with_age(backup_time(path), datetime.now()),
                "counts": counts}

    def backup_restore(self, name):
        """Put a backup in place of the library; the current library is backed up first."""
        path = self._backup_path(name)
        ok, error = self.app.restore_backup(path)
        if not ok:
            raise BridgeError("restore_failed", _("Falha ao restaurar: {error}").format(error=error))
        return {"name": name, "when": time_format.absolute_stamp(backup_time(path), datetime.now())}

    def library_export_text(self):
        """The library file as it is on disk; the window saves it where the person chooses."""
        try:
            with open(self.app.snippets_file, encoding="utf-8") as handle:
                text = handle.read()
        except OSError as error:
            raise BridgeError("export_failed", _("Falha ao exportar: {error}").format(error=error)) from error
        return {"text": text, "fileName": "snippets-export.json"}

    def _import_document(self, text):
        """The library document in ``text``, or a refusal saying why it cannot be imported."""
        if not isinstance(text, str):
            raise BridgeError("bad_params", "text must be a string")
        try:
            data = json.loads(text)
        except ValueError as error:
            raise BridgeError("invalid", _("Arquivo inválido: {error}").format(error=error)) from error
        document, error = self.app.read_import_document(data)
        if error:
            raise BridgeError("invalid", error)
        return document

    def library_import_preview(self, text):
        """``{merge, replace}`` change counts for the file the window read."""
        return self.app.import_change_counts(self._import_document(text))

    def library_import(self, text, mode):
        """Import the file the window read: ``merge`` or ``replace``, the current library backed up first."""
        if mode not in ("merge", "replace"):
            raise BridgeError("bad_params", f"unsupported mode {mode!r}")
        ok, error = self.app.apply_import(self._import_document(text), mode)
        if not ok:
            raise BridgeError("import_failed", error)
        return {"mode": mode}

    # -- settings ----------------------------------------------------------

    def settings_set(self, key, value):
        """Persist one Configurações choice, then apply it the way the Tk cards do."""
        app = self.app
        valid = {
            "language": value in i18n.LANGUAGES,
            "appearance": value in ui_theme.APPEARANCE_CHOICES,
            "density": value in DENSITY_CHOICES,
            "terminatorMode": isinstance(value, bool),
        }
        if not valid.get(key, False):
            raise BridgeError("bad_params", f"unsupported setting {key!r}={value!r}")
        stored_key = "terminator_mode" if key == "terminatorMode" else key
        if not app._persist_settings({stored_key: value}):
            raise BridgeError("save_failed", _("Não foi possível salvar."))
        if key == "language":
            i18n.set_language(value)
            app.refresh_tray_menu()
        elif key == "appearance":
            ui_theme.set_preference(value)
        elif key == "density":
            ui_theme.set_density(value)
        else:
            app.terminator_mode = value
            app.refresh_runtime_indexes()
        return self.app_info()


    # The two optional destinations, by the health vocabulary of what happens there.
    _TRANSFERS = (("copy", "mirror_dir", "last_mirror"), ("export", "sync_export_dir", "last_sync"))

    def _transfers(self):
        """Cópia espelho and Pacote de sincronização: the folder, and what the last copy or export did."""
        app = self.app
        rows = []
        for kind, setting, record in self._TRANSFERS:
            directory = app.settings.get(setting)
            if not isinstance(directory, str) or not directory:
                rows.append({"kind": kind, "dir": None, "status": None, "failed": False})
                continue
            status, failed = health_support.describe_transfer(kind, getattr(app, record, None), datetime.now())
            rows.append({"kind": kind, "dir": directory, "status": status, "failed": failed})
        return rows

    def data_open_transfer(self, kind):
        """Abrir pasta on a failed copy or export: the destination as set, never created."""
        directory = next((self.app.settings.get(setting) for name, setting, _record in self._TRANSFERS
                          if name == kind), None)
        if not isinstance(directory, str) or not directory:
            raise BridgeError("not_found", f"no {kind} folder is set")
        self.app._open_in_shell(os.path.expanduser(directory))
        return None

    def notifications_list(self, errorsOnly=False):
        """Notificações: the kept history, newest first, optionally errors only."""
        now = datetime.now()
        rows = []
        for entry in reversed(list(self.app.notification_history)):
            kind = entry.get("kind", "info")
            if errorsOnly and kind != "error":
                continue
            rows.append({"when": notification_stamp(entry, now), "kind": kind,
                         "kindLabel": _(NOTIFICATION_KIND_LABELS.get(kind, kind)),
                         "message": entry.get("message", "")})
        return rows

    def window_save(self, value):
        """Remember where the window is and which page it shows, for the next time it opens."""
        window = normalize_manager_window(value)
        if window != value:
            raise BridgeError("bad_params", f"unusable window state {value!r}")
        if window != self.app.settings.get("manager_window") and not self.app._persist_settings(
                {"manager_window": window}):
            raise BridgeError("save_failed", _("Não foi possível salvar."))
        return None


def find_manager_executable(env=None, frozen=None, executable=None, source_dir=None):
    """Locate the Tauri manager binary, or None.

    ``SNIPTYPE_MANAGER_EXE`` wins; a packaged app ships it beside its own
    executable; a source checkout uses the release build, then the debug one.
    """
    env = os.environ if env is None else env
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    executable = sys.executable if executable is None else executable
    source_dir = os.path.dirname(os.path.abspath(__file__)) if source_dir is None else source_dir

    override = env.get("SNIPTYPE_MANAGER_EXE")
    if override:
        return override if os.path.isfile(override) else None
    if frozen:
        candidates = [os.path.join(os.path.dirname(executable), MANAGER_EXE_NAME)]
    else:
        target = os.path.join(os.path.dirname(source_dir), "ui", "src-tauri", "target")
        candidates = [os.path.join(target, build, MANAGER_EXE_NAME) for build in ("release", "debug")]
    return next((path for path in candidates if os.path.isfile(path)), None)


class ManagerProcess:
    """One running Tauri manager window and the thread that answers it."""

    def __init__(self, app, executable, bridge, *, popen=subprocess.Popen, log_path=None):
        self.app = app
        self.bridge = bridge
        self._write_lock = threading.Lock()
        stderr = open(log_path, "ab") if log_path else subprocess.DEVNULL
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.process = popen(
                [executable],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                creationflags=flags,
            )
        finally:
            if stderr is not subprocess.DEVNULL:
                stderr.close()
        self._reader = threading.Thread(target=self._read_requests, name="manager-bridge", daemon=True)
        self._reader.start()

    @property
    def alive(self):
        return self.process.poll() is None

    def send(self, message):
        line = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self.process.stdin.write(line)
                self.process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as error:
                self.app.logger.warning(f"Manager bridge write failed: {error}")

    def focus(self):
        self.send({"event": "focus"})

    def close(self):
        """Close the window: EOF on its stdin ends the Tauri process."""
        with self._write_lock:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _answer(self, raw):
        try:
            message = json.loads(raw)
        except ValueError:
            self.app.logger.warning(f"Manager bridge: ignored a line that is not JSON: {raw[:200]!r}")
            return
        try:
            response = self.app.gui.call(lambda _root: self.bridge.handle(message))
        except Exception as error:
            self.app.logger.exception("Manager bridge request failed")
            response = {"id": message.get("id") if isinstance(message, dict) else None,
                        "error": {"code": "internal", "message": str(error)}}
        self.send(response)

    def _read_requests(self):
        for raw in self.process.stdout:
            raw = raw.decode("utf-8", errors="replace").strip()
            if raw:
                self._answer(raw)
        self.process.wait()
        # A closed window holds no focus and records nothing.
        self.app._manager_window_focused = False
        self.app._hotkey_field_active = False
        self.app.logger.info(f"Manager window closed (exit {self.process.returncode}).")
