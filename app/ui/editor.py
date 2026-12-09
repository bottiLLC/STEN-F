# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any, Literal
import pandas as pd
from pydantic import ValidationError
import streamlit as st


@dataclass(frozen=True, slots=True)
class _EditorPendingDelta:
    """Immutable snapshot of pending row additions, edits, and deletions."""

    added: list[dict[str, Any]]
    edited: dict[Any, dict[str, Any]]
    deleted: list[Any]

    @property
    def has_changes(self) -> bool:
        """Return True when at least one pending mutation exists."""
        return bool(self.added or self.edited or self.deleted)


def clean_editor_text(value: object) -> str | None:
    """Sanitize DataFrame editor cell values against None, NaN, and blank strings."""
    if value is None or bool(pd.isna(value)):
        return None
    text = str(value).strip()
    return text if text else None


def _extract_editor_deltas(
    df: pd.DataFrame,
    pk_column: str,
    current_key: str,
    pending_key: str,
) -> _EditorPendingDelta:
    """Extract added, edited, and deleted deltas mapped to primary keys."""
    state = st.session_state.get(current_key, {})
    raw_added: list[dict[str, Any]] = state.get("added_rows", [])
    raw_edited: dict[str, dict[str, Any]] = state.get("edited_rows", {})
    raw_deleted: list[int] = state.get("deleted_rows", [])

    has_pk = pk_column in df.columns
    pk_edited_map: dict[Any, dict[str, Any]] = (
        {
            df.iloc[int(i)][pk_column]: {k: v for k, v in c.items() if k != "selected"}
            for i, c in raw_edited.items()
            if int(i) < len(df) and any(k != "selected" for k in c)
        }
        if has_pk
        else {}
    )
    pk_deleted_list: list[Any] = (
        [df.iloc[i][pk_column] for i in raw_deleted if i < len(df)] if has_pk else []
    )
    added_list = [{k: v for k, v in r.items() if k != "selected"} for r in raw_added]

    if added_list or pk_edited_map or pk_deleted_list:
        st.session_state[pending_key] = {
            "added": added_list,
            "edited": pk_edited_map,
            "deleted": pk_deleted_list,
        }
    elif pending_key in st.session_state:
        pending = st.session_state[pending_key]
        added_list = pending.get("added", [])
        pk_edited_map = pending.get("edited", {})
        pk_deleted_list = pending.get("deleted", [])

    return _EditorPendingDelta(
        added=added_list,
        edited=pk_edited_map,
        deleted=pk_deleted_list,
    )


def _render_editor_action_bar(
    current_key: str,
    version_key: str,
    pending_key: str,
    delta: _EditorPendingDelta,
    on_commit: Callable[
        [list[dict[str, Any]], dict[Any, dict[str, Any]], list[Any]], Any
    ],
) -> None:
    """Render change summary and Cancel/Save buttons for pending editor deltas."""
    col_info, col_actions = st.columns([5, 4])
    with col_info:
        st.info(
            f"変更が検出されました（追加: {len(delta.added)}件, "
            f"更新: {len(delta.edited)}件, 削除: {len(delta.deleted)}件）"
        )
    with col_actions:
        with st.container(horizontal=True, horizontal_alignment="right"):
            if st.button(
                "取消",
                key=f"btn_cancel_{current_key}",
                icon=":material/close:",
                width="content",
                help="保存されていない追加・編集・削除を破棄して元の状態に戻します",
            ):
                st.session_state.pop(pending_key, None)
                st.session_state[version_key] += 1
                st.toast("編集内容を取り消しました", icon=":material/undo:")
                st.rerun()
            if st.button(
                "保存",
                type="primary",
                key=f"btn_commit_{current_key}",
                icon=":material/save:",
                width="content",
            ):
                try:
                    commit_ok = on_commit(delta.added, delta.edited, delta.deleted)
                    if commit_ok is False:
                        return
                except Exception as err:
                    st.error(f"変更の保存に失敗しました: {err}")
                    return

                st.session_state.pop(pending_key, None)
                st.session_state[version_key] += 1
                st.toast("変更を保存しました", icon=":material/check:")
                st.rerun()


def render_accounting_editor(
    df: pd.DataFrame,
    pk_column: str = "id",
    base_key: str = "acct_editor",
    on_commit: (
        Callable[[list[dict[str, Any]], dict[Any, dict[str, Any]], list[Any]], Any]
        | None
    ) = None,
    column_config: dict[str, Any] | None = None,
    column_order: list[str] | None = None,
    disabled: bool = False,
    num_rows: Literal["fixed", "dynamic", "add", "delete"] = "dynamic",
    hide_index: bool = True,
) -> pd.DataFrame:
    """Render autonomous accounting data editor with Key Rotation, PK tracking, and cancellation.

    Args:
        df: Target pandas DataFrame to display and edit.
        pk_column: Primary key column name.
        base_key: Streamlit widget unique state base identifier.
        on_commit: Callback invoked upon commit (added_list, pk_edited_map, pk_deleted_list).
        column_config: Column presentation and validation configurations.
        column_order: Display order of columns. Columns omitted are hidden from UI.
        disabled: Whether the table is in read-only mode.
        num_rows: Dynamic, fixed, add-only, or delete-only row count mode.
        hide_index: Whether index column is hidden.

    Returns:
        Edited pandas DataFrame.
    """
    version_key = f"{base_key}_version"
    if version_key not in st.session_state:
        st.session_state[version_key] = 0

    current_key = f"{base_key}_v{st.session_state[version_key]}"
    pending_key = f"{current_key}_pending"

    edited_df = st.data_editor(
        df,
        column_config=column_config,
        column_order=column_order,
        num_rows=num_rows if not disabled else "fixed",
        disabled=disabled,
        width="stretch",
        hide_index=hide_index,
        key=current_key,
    )

    delta = _extract_editor_deltas(df, pk_column, current_key, pending_key)
    if on_commit and delta.has_changes:
        _render_editor_action_bar(
            current_key,
            version_key,
            pending_key,
            delta,
            on_commit,
        )

    return edited_df


def format_counterparty_validation_error(
    err: Exception, name: str, raw_inv: Any
) -> str:
    """Format Counterparty validation error into user-actionable Japanese message."""
    if isinstance(err, ValidationError):
        messages: list[str] = []
        for e in err.errors():
            loc = e.get("loc", ())
            if "invoice_number" in loc:
                inv_str = str(raw_inv or "").strip()
                cleaned = re.sub(r"[\s\-]", "", inv_str)
                digits = re.sub(r"^[Tt]", "", cleaned)
                if digits.isdigit():
                    if len(digits) < 13:
                        messages.append(
                            f"インボイス番号の桁数が不足しています（13桁必要ですが現在{len(digits)}桁です: '{raw_inv}'）。"
                            "「T」+数字13桁、または数字13桁を入力してください。"
                        )
                    else:
                        messages.append(
                            f"インボイス番号の桁数が超過しています（13桁必要ですが現在{len(digits)}桁です: '{raw_inv}'）。"
                            "「T」+数字13桁、または数字13桁を入力してください。"
                        )
                else:
                    messages.append(
                        f"インボイス番号の形式が正しくありません（入力値: '{raw_inv}'）。"
                        "「T」+数字13桁、または数字13桁を入力してください。"
                    )
            elif "name" in loc:
                messages.append("会社名を入力してください。")
            else:
                messages.append(f"{loc}: {e.get('msg')}")
        return f"取引先「{name}」: " + " / ".join(messages)
    return f"取引先「{name}」: {err}"
