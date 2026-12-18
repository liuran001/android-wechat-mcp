# Android WeChat setup plugin

This package is a separate DSH-go Host plugin that registers the
`wechat_initialize` tool.

It must be installed together with the main bundle from the repository root
(`@local/android-wechat-mcp`). The setup plugin calls dsh-go's phone shell tool
to install native helpers, discover WeChat accounts, build isolated indexes,
start read-only readers, and prepare local voice support.

Install both bundles, reload, then call:

```text
wechat_initialize(mode="status")
wechat_initialize(mode="full")
```

If phone control is locked, the tool returns a clear error instead of retrying.
