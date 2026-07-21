"""utils.py — Shared utilities for coortx-core modules."""
import functools
import logging
import os
import traceback

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

log = logging.getLogger('coortx')

def safe_render(fallback_title='Page'):
    """Decorator: catches exceptions in page builders, returns graceful error card."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                log.error(f'{fn.__name__} failed: {e}', exc_info=True)
                err_detail = traceback.format_exc()
                # Return a minimal error page (page() may not be available)
                return (
                    f'<div style="max-width:600px;margin:40px auto;padding:24px;'
                    f'background:rgba(15,19,31,.9);border:1px solid rgba(251,113,133,.3);'
                    f'border-radius:16px;">'
                    f'<h2 style="color:var(--danger);margin:0 0 12px;">⚠️ {fallback_title} Error</h2>'
                    f'<p style="color:var(--text-soft);">{type(e).__name__}: {str(e)[:200]}</p>'
                    f'<details><summary style="color:var(--muted);cursor:pointer;font-size:12px;">Details</summary>'
                    f'<pre style="font-size:10px;color:var(--faint);white-space:pre-wrap;margin-top:8px;">{err_detail}</pre></details>'
                    f'<a href="/cockpit" style="display:inline-block;margin-top:12px;padding:8px 14px;'
                    f'background:rgba(255,255,255,.05);border:1px solid var(--border);'
                    f'border-radius:8px;color:var(--text-soft);text-decoration:none;font-size:13px;">← Cockpit</a></div>'
                )
        return wrapper
    return decorator


def esc(text):
    """HTML-escape a string. Safe fallback if text is None."""
    if text is None:
        return ''
    import html
    return html.escape(str(text))


def tag(name, content='', **attrs):
    """Build an HTML tag safely. All attribute values are auto-escaped.
    
    Usage:
        tag('div', 'hello', class_='card', id='main')
        tag('a', 'Click', href='/page', title='Go somewhere')
        tag('input', type='text', value=user_input)  # safe even with quotes
    """
    import html as _html
    attr_str = ''
    for k, v in attrs.items():
        if v is None:
            continue
        # Convert class_ to class (Python keyword workaround)
        k = k.rstrip('_') if k.endswith('_') else k
        # Convert underscores to hyphens for data attributes
        k = k.replace('__', '-')
        attr_str += f' {k}="{_html.escape(str(v))}"'
    if name in ('input', 'img', 'br', 'hr', 'meta', 'link'):
        return f'<{name}{attr_str}>'
    return f'<{name}{attr_str}>{content}</{name}>'


def tags(*children, sep=''):
    """Join multiple HTML fragments."""
    return sep.join(str(c) for c in children if c)


def div(content='', **attrs):
    return tag('div', content, **attrs)

def span(content='', **attrs):
    return tag('span', content, **attrs)

def a(content='', **attrs):
    return tag('a', content, **attrs)

def button(content='', **attrs):
    return tag('button', content, **attrs)
