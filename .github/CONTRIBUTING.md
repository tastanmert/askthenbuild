# Contributing to askthenbuild

Bug reports, ideas and pull requests are welcome.

- Something is broken: [open an issue](https://github.com/tastanmert/askthenbuild/issues/new/choose).
- You have a question or want to show how you use it: [start a discussion](https://github.com/tastanmert/askthenbuild/discussions).
- You found a security problem: follow the [security policy](SECURITY.md).

## Pull requests

For a new setting or a change in when the gate closes, open an issue or a discussion first. Small fixes can go straight to a pull request.

The plugin uses only the Python standard library and has to work on Python 3.9. Please keep it that way.

## Test

```bash
python3 -m unittest discover -s tests
claude --plugin-dir .
```

Add a test for the case you fix. If the gate refused or allowed something by mistake, use the command or message that caused it.

By contributing you agree that your work is released under the [MIT license](../LICENSE).
