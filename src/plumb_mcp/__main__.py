"""`plumb-mcp` / `python -m plumb_mcp`: the MCP server over stdio."""


def main():
    from .server import main as run
    run()


if __name__ == "__main__":
    main()
