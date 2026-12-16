"""Workflow YAML read the way a check must read it to judge what GitHub runs.

GitHub reads workflows as YAML 1.2, where `on:` is a key and not a boolean, so
every scalar stays a string here. A duplicate key, an anchor, an alias, a tag
or a second document is refused instead of guessed: a check that cannot read a
file the way GitHub does must say so, not grade what it guessed.
"""

try:
    import yaml
except ModuleNotFoundError:
    raise ModuleNotFoundError(
        'workflow_yaml needs PyYAML, which this interpreter lacks: pip install PyYAML'
    ) from None


class RefusedError(ValueError):
    """The text is not a workflow file this reader can judge."""


class _Loader(yaml.BaseLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None) is not None:
            raise RefusedError(f'line {line}: anchors and aliases are refused')
        if getattr(event, 'tag', None) is not None:
            raise RefusedError(f'line {line}: explicit tags are refused')
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise RefusedError(
                    f'line {key_node.start_mark.line + 1}: a key that is not a scalar'
                )
            if key in seen:
                raise RefusedError(f'line {key_node.start_mark.line + 1}: duplicate key {key!r}')
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load(text):
    """The one document in `text`, every scalar a string; RefusedError when it is
    not plain YAML 1.2 this reader can judge."""
    try:
        return yaml.load(text, Loader=_Loader)  # noqa: S506 (BaseLoader builds strings, lists and dicts only)
    except yaml.MarkedYAMLError as err:
        mark = err.problem_mark or err.context_mark
        where = f'line {mark.line + 1}: ' if mark else ''
        raise RefusedError(f'{where}{err.problem or err.context}') from None
    except yaml.YAMLError as err:
        raise RefusedError(str(err)) from None
