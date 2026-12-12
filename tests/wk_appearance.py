"""Run the appearance DOM assertions and capture PNGs in an isolated WebKit window."""

import argparse
from pathlib import Path

from wk_chat_ux_batch1 import acceptance


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    output = parser.parse_args().output.resolve()
    acceptance(output, ['appearance'], test_script='wk_appearance.js')
    acceptance(output, ['blocked-storage'], test_script='wk_appearance.js', prelude="""
        Object.defineProperty(window, 'localStorage', {
          get() { throw new DOMException('Storage blocked', 'SecurityError'); }
        });
    """)
