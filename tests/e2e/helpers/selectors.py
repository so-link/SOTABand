"""集中管理 E2E 选择器锚点。

生产代码只允许新增 data-testid / aria-label；这里只引用锚点，不写业务选择器。
"""

from __future__ import annotations


class S:
    # 布局 / 认证
    layout_root = "main-layout"
    login_root = "login-dialog"
    login_username = "login-username"
    login_password = "login-password"
    login_submit = "login-submit"
    login_error = "login-error"
    topbar_login = "topbar-login"
    user_menu = "user-menu"
    logout_button = "logout-button"
    open_settings = "open-settings"
    open_users = "open-users"
    open_orchestration = "open-orchestration"
    open_task_monitor = "open-task-monitor"

    # 左栏
    left_tab_files = "left-tab-files"
    left_tab_resources = "left-tab-resources"
    resource_root = "resource-browser"
    file_tree_root = "file-tree"
    file_preview_root = "file-preview"

    # 中栏
    chat_root = "chat-view"
    chat_messages = "chat-message-list"
    chat_input = "chat-input"
    chat_send = "chat-send"
    chat_stop = "chat-stop"
    data_preview_root = "data-preview"
    data_preview_title = "data-preview-title"
    data_preview_error = "data-preview-error"
    data_preview_files = "data-preview-files"
    data_preview_file_row = "data-preview-file-row"
    data_preview_image = "data-preview-image"
    data_preview_spec = "data-preview-spec"
    data_preview_add_files = "data-preview-add-files"
    data_preview_add_folder = "data-preview-add-folder"
    data_preview_add_files_input = "data-preview-add-files-input"
    data_preview_add_folder_input = "data-preview-add-folder-input"
    data_preview_readonly = "data-preview-readonly"
    data_preview_edit_error = "data-preview-edit-error"
    data_table_root = "data-table-preview"
    markdown_root = "markdown-preview"
    text_root = "text-preview"

    tool_detail_root = "tool-detail"
    tool_detail_name = "tool-detail-name"
    tool_md_toggle = "tool-md-toggle"
    tool_code_toggle = "tool-code-toggle"
    agent_detail_root = "agent-detail"
    agent_detail_name = "agent-detail-name"
    agent_md_toggle = "agent-md-toggle"
    agent_code_toggle = "agent-code-toggle"
    agent_service_badge = "agent-service-badge"
    tool_versions_toggle = "tool-versions-toggle"
    tool_versions_panel = "tool-versions-panel"
    tool_version_preview = "tool-version-preview"
    agent_versions_toggle = "agent-versions-toggle"
    agent_versions_panel = "agent-versions-panel"
    agent_version_preview = "agent-version-preview"
    tool_flowchart_toggle = "tool-flowchart-toggle"
    tool_flowchart_panel = "tool-flowchart-panel"
    tool_fork_diff = "tool-fork-diff"
    tool_fork_diff_rebuild_base = "tool-fork-diff-rebuild-base"
    agent_flowchart_toggle = "agent-flowchart-toggle"
    agent_flowchart_panel = "agent-flowchart-panel"
    agent_fork_diff = "agent-fork-diff"
    spec_refine_input = "spec-refine-input"
    spec_refine_submit = "spec-refine-submit"
    spec_refine_result = "spec-refine-result"
    tool_editor_md = "tool-editor-md"
    repository_root = "tool-repository"
    repository_count = "tool-repository-count"
    dataset_repository_root = "dataset-repository"
    settings_root = "settings-view"
    users_root = "users-view"
    cron_root = "cron-jobs-view"
    orchestration_root = "orchestration-view"
    task_monitor_root = "task-monitor-view"
    run_operation = "run-operation"
    run_artifact = "run-artifact"

    @staticmethod
    def resource_section(resource_type: str) -> str:
        return f"resource-section-{resource_type}"

    @staticmethod
    def resource_count(resource_type: str) -> str:
        return f"resource-count-{resource_type}"

    @staticmethod
    def resource_row(resource_type: str, resource_id: str) -> str:
        return f"resource-row-{resource_type}-{resource_id}"

    @staticmethod
    def file_node(name: str) -> str:
        return f"file-node-{name}"

    @staticmethod
    def data_file_row(name: str) -> str:
        return f"data-file-row-{name}"

    @staticmethod
    def data_delete_file(path: str) -> str:
        return f"data-preview-delete-file-{path}"

    @staticmethod
    def data_delete_dir(path: str) -> str:
        return f"data-preview-delete-dir-{path}"

    @staticmethod
    def view_tab(view_id: str) -> str:
        return f'[data-view="{view_id}"]'
