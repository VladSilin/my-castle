"""Classify launches without modifying the argv passed to the harness."""


def interactive(arguments, *, excluded_options, excluded_commands, value_options=(),
                list_options=()):
    remaining = iter(arguments)
    argument = next(remaining, None)
    first_positional = True
    while argument is not None and argument != "--":
        option, equals, _ = argument.partition("=")
        if option in excluded_options:
            return False
        if option.startswith("-") and not option.startswith("--") and len(option) > 2:
            for character in option[1:]:
                short = "-" + character
                if short in excluded_options:
                    return False
                if short in value_options or short in list_options:
                    break
        if option in value_options and not equals:
            argument = next(remaining, None)
            # Optional values can be omitted immediately before another flag.
            if argument is not None and not argument.startswith("-"):
                argument = next(remaining, None)
            continue
        if option in list_options:
            argument = next(remaining, None)
            while argument is not None and not argument.startswith("-"):
                argument = next(remaining, None)
            continue
        if first_positional and not argument.startswith("-"):
            if argument in excluded_commands:
                return False
            first_positional = False
        argument = next(remaining, None)
    return True
