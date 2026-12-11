BULLETIN_INLINE_STYLE = (
    'padding:8px 14px; border:0; border-left:14px solid #00274c; '
    'border-radius:0; background:#f4f3f2; color:#00274c;'
)


def style_bulletins(bodytext):
    return bodytext.replace(
        'class="alert alert-primary"',
        f'class="alert alert-primary" style="{BULLETIN_INLINE_STYLE}"',
    )