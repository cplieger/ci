"""Workflow command lines, and plain log lines, whose values cannot end the line or open a command.

The escaping is the Actions toolkit's:
https://github.com/actions/toolkit/blob/main/packages/core/src/command.ts
"""

from __future__ import annotations

import sys
import traceback
from string.templatelib import Template, convert
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

NAMES = frozenset({'error', 'warning', 'notice', 'group', 'endgroup'})
# Every plain log line say writes starts with this, so the runner never reads one as a command.
SAY_PREFIX = '- '


def escape_data(value: str) -> str:
    """VALUE as a command's message: %, CR and LF escaped."""
    return value.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def escape_line(value: str) -> str:
    """VALUE in a plain line: CR and LF shown as \\r and \\n, so it cannot end the line.

    The runner decodes %25, %0D and %0A only inside a command, so a plain line
    escapes nothing else and shows % as itself.
    """
    return value.replace('\r', '\\r').replace('\n', '\\n')


def shown(value: str) -> str:
    """VALUE on one line, no two values alike: a backslash and each character that
    is not printable written as a Python string literal writes it."""
    return ''.join(c if c.isprintable() and c != '\\' else repr(c)[1:-1] for c in value)


def escape_property(value: str) -> str:
    """VALUE as a command's property value: the message escaping plus : and ,."""
    return escape_data(value).replace(':', '%3A').replace(',', '%2C')


def command(name: str, message: object = '', **properties: object) -> str:
    """The `::NAME key=value,...::MESSAGE` line; a property whose value is falsy is left out, as the toolkit does."""
    if name not in NAMES:
        raise ValueError(f'{name!r} is not a workflow command this module writes')
    props = ','.join(f'{k}={escape_property(str(v))}' for k, v in properties.items() if v)
    return f'::{name}{" " + props if props else ""}::{escape_data(str(message))}'


def render(msg: Template, quote: Callable[[str], str] = str) -> str:
    """MSG's text, each interpolated value passed through QUOTE and each literal part kept.

    A t-string's literal parts are what the script wrote and its values are
    data, so this is the one place data gets its escaping.
    """
    if not isinstance(msg, Template):
        raise TypeError(f'a log line is a t-string, not {type(msg).__name__}')
    out = []
    for part in msg:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part.value, Template):
            out.append(render(part.value, quote))
        else:
            out.append(quote(format(convert(part.value, part.conversion), part.format_spec)))
    return ''.join(out)


def say(msg: Template, *, file: TextIO | None = None) -> None:
    """Log MSG as one plain line behind SAY_PREFIX, each value through escape_line (gha-log.sh gha_say's twin).

    The runner also reads `##[command]` anywhere in a line that is not a `::` command
    (actions/runner ActionCommand.TryParse), so every `##[` is broken, the script's own
    text included.
    """
    print(line(msg), file=file)


def line(msg: Template) -> str:
    """The line say writes for MSG."""
    return inert(SAY_PREFIX + render(msg, escape_line))


def lines(text: str) -> list[str]:
    """The lines say_lines writes for TEXT."""
    return [inert(SAY_PREFIX + escape_line(each)) for each in text.splitlines()]


def say_lines(text: str, *, file: TextIO | None = None) -> None:
    for each in lines(text):
        print(each, file=file)


def inert(text: str) -> str:
    """TEXT, already line-escaped, with every `##[` broken (see say)."""
    return text.replace('##[', '#%23[')


def run_main(main: Callable[[], int | None]) -> int:
    """MAIN's exit code; a SystemExit message is written as an error command and an
    uncaught error's traceback through say, so neither starts a command of its own."""
    try:
        return main() or 0
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            return exc.code or 0
        print(command('error', exc.code), file=sys.stderr)
        return 1
    except Exception:
        say_lines(traceback.format_exc(), file=sys.stderr)
        return 1
