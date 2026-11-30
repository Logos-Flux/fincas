from django.apps import AppConfig
from django.core.checks import Error, Warning, register


class ChatConfig(AppConfig):
    name = "chat"
    verbose_name = "ERP Chat Assistant"


@register()
def check_chat_tool_server(app_configs, **kwargs):
    """The chat is pointed at an MCP server but has no key to sign in with."""
    from django.conf import settings

    if getattr(settings, "CHAT_TOOLS_VIA_MCP", False) and not getattr(settings, "CHAT_MCP_API_KEY", ""):
        return [Error(
            "CHAT_TOOLS_VIA_MCP is on but CHAT_MCP_API_KEY is empty.",
            hint="Create the chat's service account key (manage.py create_api_key "
                 "--name staff-chat --role staff-chat) and set CHAT_MCP_API_KEY, "
                 "or turn CHAT_TOOLS_VIA_MCP off.",
            id="chat.E001",
        )]
    return []


@register()
def check_chat_has_tools(app_configs, **kwargs):
    """The chat calls tools in-process, and the library they need is missing."""
    import importlib.util

    from django.conf import settings

    if getattr(settings, "CHAT_TOOLS_VIA_MCP", False) or importlib.util.find_spec("mcp") is not None:
        return []
    return [Warning(
        "The staff chat has no ERP tools: the 'mcp' package is not installed.",
        hint="Install the 'mcp' extra (pip install 'fincas[mcp]'), or turn on "
             "CHAT_TOOLS_VIA_MCP and point the chat at an MCP server.",
        id="chat.W001",
    )]
