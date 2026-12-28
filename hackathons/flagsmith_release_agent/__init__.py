import sys
import os
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

def health():
    import asyncio
    import flagsmith_client
    async def check():
        async with flagsmith_client.FlagsmithClient() as client:
            flags = await client.list_flags()
            return {
                "ok": True,
                "flags_count": len(flags),
                "api_connected": True,
                "details": [f"Found flag: {f.name} (enabled={f.enabled})" for f in flags]
            }
    return asyncio.run(check())
