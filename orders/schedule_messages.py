def render_schedule_message_template(template, entry):
    if not template:
        return ''

    date_text = f'{entry.date:%A}, {entry.date.day} {entry.date:%B} {entry.date.year}'
    replacements = {
        '{{customer}}': entry.customer or 'customer',
        '{{service}}': entry.title,
        '{{date}}': date_text,
        '{{time}}': entry.time.strftime('%I:%M %p').lstrip('0'),
        '{{location}}': entry.location or 'location to be confirmed',
        '{{reference}}': entry.reference or '',
    }
    message = template.message
    for placeholder, value in replacements.items():
        message = message.replace(placeholder, value)
    return message.strip()
