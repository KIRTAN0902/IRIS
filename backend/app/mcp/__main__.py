"""Allow running `python -m app.mcp --client <name>` as an alias for `app.mcp.server`."""

from app.mcp.server import main

if __name__ == "__main__":
    main()
