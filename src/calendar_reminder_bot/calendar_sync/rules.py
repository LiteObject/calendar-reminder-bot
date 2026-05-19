IGNORE_TITLE_TAGS = ("[no-reminder]", "[calendar-only]", "[ignore]")


def is_actionable_title(title: str) -> bool:
    lowered = title.lower()
    return not any(tag in lowered for tag in IGNORE_TITLE_TAGS)
