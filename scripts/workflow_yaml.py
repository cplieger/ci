"""Workflow YAML read the way a check must read it to judge what GitHub runs.

GitHub reads `on:` as a key, where a YAML 1.1 reader makes it the boolean true.
This reader keeps every scalar a string, so `on` stays a key and a check
compares the text a value holds as written. It reads a subset of what GitHub accepts: a duplicate key, an anchor, an alias, a
tag or a second document is refused instead of guessed, since a check that
cannot be sure how GitHub reads a file must say so, not grade what it guessed.
"""

try:
    import yaml
except ModuleNotFoundError:
    raise ModuleNotFoundError(
        'workflow_yaml needs PyYAML, which this interpreter lacks: pip install PyYAML'
    ) from None


class RefusedError(ValueError):
    """The text is not a workflow file this reader can judge. `line` is the
    1-based line it stopped at, or None; `reason`, for a refusal of this reader's
    own, says why in words that quote nothing from the text."""

    def __init__(self, message, line=None, reason=None):
        super().__init__(message)
        self.line = line
        self.reason = reason


class _Loader(yaml.BaseLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None) is not None:
            reason = 'anchors and aliases are refused'
            raise RefusedError(f'line {line}: {reason}', line, reason)
        if getattr(event, 'tag', None) is not None:
            reason = 'explicit tags are refused'
            raise RefusedError(f'line {line}: {reason}', line, reason)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            line = key_node.start_mark.line + 1
            if not isinstance(key, str):
                reason = 'a key that is not a scalar'
                raise RefusedError(f'line {line}: {reason}', line, reason)
            if key in seen:
                reason = 'a duplicate key'
                raise RefusedError(f'line {line}: {reason}', line, reason)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load(text):
    """The one document in `text`, every scalar a string; RefusedError when it is
    not plain YAML 1.2 this reader can judge."""
    try:
        return yaml.load(text, Loader=_Loader)  # noqa: S506 (BaseLoader builds strings, lists and dicts only)
    except yaml.MarkedYAMLError as err:
        mark = err.problem_mark or err.context_mark
        line = mark.line + 1 if mark else None
        where = f'line {line}: ' if line else ''
        raise RefusedError(f'{where}{err.problem or err.context}', line) from None
    except yaml.YAMLError as err:
        raise RefusedError(str(err)) from None
    except RecursionError:
        reason = 'nesting too deep'
        raise RefusedError(reason, None, reason) from None
