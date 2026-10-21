"""Russian command-line help, including the dependency-free installer."""
from __future__ import annotations

import argparse
import sys


class RussianHelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix=prefix or "Запуск: ")


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", RussianHelpFormatter)
        kwargs.setdefault("add_help", False)
        super().__init__(*args, **kwargs)
        self._positionals.title = "Позиционные параметры"
        self._optionals.title = "Параметры"
        self.add_argument("-h", "--help", action="help", help="Показать справку и выйти")

    def error(self, message):
        for source, translated in (
            ("the following arguments are required:", "необходимо указать параметры:"),
            ("unrecognized arguments:", "неизвестные параметры:"),
            ("expected one argument", "необходимо указать значение"),
            ("expected at least one argument", "необходимо указать хотя бы одно значение"),
            ("expected at most one argument", "допускается только одно значение"),
            ("not allowed with argument", "нельзя использовать вместе с параметром"),
            ("invalid choice:", "недопустимое значение:"),
            ("choose from", "допустимые значения:"),
            ("argument ", "параметр "),
        ):
            message = message.replace(source, translated)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: ошибка параметров: {message}\n")
