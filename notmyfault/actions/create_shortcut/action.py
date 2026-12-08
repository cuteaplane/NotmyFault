from notmyfault.plugin_api import action_values, platform


def run_with_context(action_info, params, context):
    params = action_values(params)
    return platform.desktop.create_shortcut(
        str(params.get("target_path", "") or ""),
        str(params.get("location", "desktop") or "desktop"),
        str(params.get("name", "") or "").strip(),
        arguments=str(params.get("arguments", "") or ""),
        icon=str(params.get("icon_path", "") or ""),
        working_directory=str(params.get("working_directory", "") or ""),
    )
