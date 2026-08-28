from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pygame


WIDTH, HEIGHT = 960, 600
FPS = 30
SUCCESS_CLOSE_SECONDS = 7
ERROR_CLOSE_SECONDS = 15


def load_font(size: int, bold: bool = False):
    for name in ("DejaVu Sans", "Noto Sans", "Liberation Sans", None):
        font = pygame.font.SysFont(name, size, bold=bold)
        if font:
            return font
    return pygame.font.Font(None, size)


def wrap_text(text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if font.size(candidate)[0] <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def read_result(path: Path, return_code: int) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        if return_code == 0:
            return {
                "status": "success",
                "title": "Синхронизация завершена",
                "message": "SaveSync завершил работу успешно.",
            }
        return {
            "status": "error",
            "title": "Ошибка синхронизации",
            "message": (
                f"SaveSync завершился с кодом {return_code}. "
                "Подробности записаны в журнал."
            ),
        }


def is_close_event(event: pygame.event.Event, result_ready: bool) -> bool:
    if event.type == pygame.QUIT:
        return True
    if not result_ready:
        return False

    if event.type == pygame.KEYDOWN:
        return event.key in (
            pygame.K_RETURN,
            pygame.K_ESCAPE,
            pygame.K_SPACE,
            pygame.K_KP_ENTER,
        )

    if event.type == pygame.JOYBUTTONDOWN:
        return True

    controller_button_down = getattr(pygame, "CONTROLLERBUTTONDOWN", None)
    if controller_button_down is not None and event.type == controller_button_down:
        return True

    if event.type in (pygame.MOUSEBUTTONDOWN, pygame.FINGERDOWN):
        return True

    return False


def main() -> int:
    os.environ.setdefault("SDL_VIDEO_CENTERED", "1")
    pygame.init()
    pygame.joystick.init()

    screen = pygame.display.set_mode((WIDTH, HEIGHT))
    pygame.display.set_caption("SaveSync")
    clock = pygame.time.Clock()
    title_font = load_font(42, bold=True)
    body_font = load_font(29)
    small_font = load_font(23)

    joysticks = []
    for index in range(pygame.joystick.get_count()):
        joystick = pygame.joystick.Joystick(index)
        joystick.init()
        joysticks.append(joystick)

    result_file = Path(tempfile.mkstemp(prefix="savesync-result-", suffix=".json")[1])
    command = [
        sys.executable,
        str(Path(__file__).with_name("save_sync.py")),
        "--config",
        "config.yaml",
        "--result-file",
        str(result_file),
    ]
    process = subprocess.Popen(command, cwd=Path(__file__).parent)
    started = time.monotonic()
    result: dict | None = None
    result_shown_at: float | None = None

    running = True
    while running:
        for event in pygame.event.get():
            if is_close_event(event, result is not None):
                running = False

        if result is None:
            return_code = process.poll()
            if return_code is not None:
                result = read_result(result_file, return_code)
                result_shown_at = time.monotonic()

        screen.fill((24, 27, 32))
        if result is None:
            dots = "." * (int((time.monotonic() - started) * 2) % 4)
            title = "SaveSync"
            message = f"Идёт синхронизация{dots}"
            hint = "Не закрывайте приложение"
        else:
            title = str(result.get("title", "SaveSync"))
            message = str(result.get("message", "Операция завершена."))
            status = str(result.get("status", "success")).lower()
            close_after = ERROR_CLOSE_SECONDS if status == "error" else SUCCESS_CLOSE_SECONDS
            elapsed = time.monotonic() - (result_shown_at or time.monotonic())
            remaining = max(0, int(close_after - elapsed + 0.999))
            hint = f"Закроется автоматически через {remaining} сек. Нажмите любую кнопку, чтобы закрыть сейчас"
            if elapsed >= close_after:
                running = False

        title_surface = title_font.render(title, True, (245, 245, 245))
        screen.blit(title_surface, ((WIDTH - title_surface.get_width()) // 2, 105))

        y = 220
        for line in wrap_text(message, body_font, WIDTH - 160):
            surface = body_font.render(line, True, (225, 225, 225))
            screen.blit(surface, ((WIDTH - surface.get_width()) // 2, y))
            y += 42

        hint_surface = small_font.render(hint, True, (170, 175, 185))
        screen.blit(hint_surface, ((WIDTH - hint_surface.get_width()) // 2, HEIGHT - 85))
        pygame.display.flip()
        clock.tick(FPS)

    if process.poll() is None:
        process.terminate()
    try:
        result_file.unlink(missing_ok=True)
    except Exception:
        pass
    pygame.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
