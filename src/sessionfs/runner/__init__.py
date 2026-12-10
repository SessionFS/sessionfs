"""Personal auto-reviewer runner (``sfs runner``).

The runner pulls ``draft_for_me`` review requests from SessionFS, fetches only
the requested commits into a throwaway bare repository on this machine, asks
the configured model for a review and posts back findings and usage. Code
never leaves the machine except inside the (DLP-scanned) model prompt; the
server only ever receives paths, findings, coverage and token counts.
"""
