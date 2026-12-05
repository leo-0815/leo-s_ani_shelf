from html import escape


def product_form(*rows: tuple[str, str]) -> str:
    return '<form id="cart-form">' + ''.join(
        f'<div class="book-row"><div class="tit">{escape(label)}</div>'
        f'<div class="content">{escape(value)}</div></div>'
        for label, value in rows
    ) + '</form>'
