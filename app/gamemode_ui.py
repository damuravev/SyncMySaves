from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pygame
from core.layout import ROOT
from core.progress import current_speed_bps, scan_summary


BASE_WIDTH, BASE_HEIGHT = 960, 600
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
                "message": "SyncMySaves завершил работу успешно.",
            }
        return {
            "status": "error",
            "title": "Ошибка синхронизации",
            "message": (
                f"SyncMySaves завершился с кодом {return_code}. "
                "Подробности записаны в журнал."
            ),
        }


def read_progress(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def format_bytes(value: float) -> str:
    units = ("Б", "КБ", "МБ", "ГБ")
    value = max(0.0, float(value))
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "Б" else f"{value:.0f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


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
    pygame.init()
    pygame.joystick.init()

    screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
    width, height = screen.get_size()
    scale = min(width / BASE_WIDTH, height / BASE_HEIGHT)
    pygame.display.set_caption("SyncMySaves")
    clock = pygame.time.Clock()
    title_font = load_font(max(28, round(42 * scale)), bold=True)
    body_font = load_font(max(21, round(29 * scale)))
    small_font = load_font(max(17, round(23 * scale)))

    joysticks = []
    for index in range(pygame.joystick.get_count()):
        joystick = pygame.joystick.Joystick(index)
        joystick.init()
        joysticks.append(joystick)

    result_fd, result_name = tempfile.mkstemp(prefix="syncmysaves-result-", suffix=".json")
    os.close(result_fd)
    progress_fd, progress_name = tempfile.mkstemp(prefix="syncmysaves-progress-", suffix=".json")
    os.close(progress_fd)
    result_file = Path(result_name)
    progress_file = Path(progress_name)
    command = [
        sys.executable,
        str(Path(__file__).with_name("sync_my_saves.py")),
        "--result-file",
        str(result_file),
        "--progress-file",
        str(progress_file),
        "--ui-mode",
    ]
    command.extend(sys.argv[1:])
    process = subprocess.Popen(command, cwd=ROOT)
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
        game_counter = ""
        if result is None:
            progress = read_progress(progress_file)
            dots = "." * (int((time.monotonic() - started) * 2) % 4)
            title = "SyncMySaves"
            game = str(progress.get("game", ""))
            done = int(progress.get("files_done", 0))
            total = int(progress.get("files_total", 0))
            game_index = int(progress.get("game_index", 0))
            game_count = int(progress.get("game_count", 0))
            if game_index and game_count:
                game_counter = f"Игра {game_index} из {game_count}"
            speed = current_speed_bps(progress)
            average_speed = float(progress.get("average_speed_bps", progress.get("speed_bps", 0)))
            operation = str(progress.get("message", "Идёт синхронизация…"))
            direction = str(progress.get("direction", "Подготовка…"))
            direction_line = f"Направление: {direction}"
            done_bytes = int(progress.get("game_bytes_done", 0))
            total_bytes = int(progress.get("game_bytes_total", 0))
            message = game or f"Идёт синхронизация{dots}"
            operation_line = f"Статус: {operation}"
            byte_progress = f"{format_bytes(done_bytes)} / {format_bytes(total_bytes)}" if total_bytes else "объём определяется"
            hint = (
                f"Файлы {done}/{total} · "
                f"Передано {byte_progress}\n"
                f"Текущая скорость {format_bytes(speed)}/с · Средняя скорость {format_bytes(average_speed)}/с"
                if game_count else "Не закрывайте приложение"
            )
            if progress.get("phase") == "scan":
                side = str(progress.get("scan_side", ""))
                direction_line = f"Сканирование: {side}"
                scan_elapsed = max(0, time.time() - float(progress.get("scan_started_at", time.time())))
                hint = scan_summary(progress, scan_elapsed)
        else:
            title = str(result.get("title", "SyncMySaves"))
            message = str(result.get("message", "Операция завершена."))
            status = str(result.get("status", "success")).lower()
            close_after = ERROR_CLOSE_SECONDS if status == "error" else SUCCESS_CLOSE_SECONDS
            elapsed = time.monotonic() - (result_shown_at or time.monotonic())
            remaining = max(0, int(close_after - elapsed + 0.999))
            operation_line = ""
            direction_line = ""
            hint = f"Закроется автоматически через {remaining} сек. Нажмите любую кнопку, чтобы закрыть сейчас"
            if elapsed >= close_after:
                running = False

        title_surface = title_font.render(title, True, (245, 245, 245))
        screen.blit(title_surface, ((width - title_surface.get_width()) // 2, round(105 * scale)))

        if game_counter:
            counter_surface = small_font.render(game_counter, True, (170, 175, 185))
            screen.blit(counter_surface, ((width - counter_surface.get_width()) // 2, round(185 * scale)))

        y = round(220 * scale)
        for line in wrap_text(message, body_font, width - round(160 * scale)):
            surface = body_font.render(line, True, (225, 225, 225))
            screen.blit(surface, ((width - surface.get_width()) // 2, y))
            y += round(42 * scale)

        if direction_line:
            direction_surface = body_font.render(direction_line, True, (110, 184, 255))
            screen.blit(direction_surface, ((width - direction_surface.get_width()) // 2, round(285 * scale)))

        if result is None:
            total_bytes = int(progress.get("game_bytes_total", 0))
            done_bytes = int(progress.get("game_bytes_done", 0))
            total_files = int(progress.get("files_total", 0))
            done_files = int(progress.get("files_done", 0))
            ratio = (done_bytes / total_bytes) if total_bytes else ((done_files / total_files) if total_files else 0.0)
            ratio = max(0.0, min(1.0, ratio))
            bar_w = min(width - round(160 * scale), round(720 * scale))
            bar_x = (width - bar_w) // 2
            bar_y, bar_h = round(355 * scale), max(18, round(28 * scale))
            radius = max(6, round(9 * scale))
            pygame.draw.rect(screen, (55, 60, 69), (bar_x, bar_y, bar_w, bar_h), border_radius=radius)
            scanning = progress.get("phase") == "scan"
            if scanning and not progress.get("scan_complete"):
                segment_w = max(1, int(bar_w * 0.2))
                position = 1 - abs((time.monotonic() * 0.8) % 2 - 1)
                segment_x = bar_x + int((bar_w - segment_w) * position)
                pygame.draw.rect(screen, (71, 156, 255), (segment_x, bar_y, segment_w, bar_h), border_radius=radius)
            else:
                if scanning:
                    ratio = 1.0
                pygame.draw.rect(screen, (71, 156, 255), (bar_x, bar_y, int(bar_w * ratio), bar_h), border_radius=radius)
            current_path = str(progress.get("scan_path", "")) if scanning else str(progress.get("path", ""))
            if scanning and not current_path:
                current_path = "корень игры"
            if current_path:
                path_line = current_path if len(current_path) <= 72 else "…" + current_path[-71:]
                kind = ("Папка" if scanning and progress.get("scan_entry_type") != "file" else "Файл")
                path_surface = small_font.render(f"{kind}: {path_line}", True, (190, 195, 205))
                screen.blit(path_surface, ((width - path_surface.get_width()) // 2, round(405 * scale)))

        if operation_line:
            operation_surface = small_font.render(operation_line, True, (190, 195, 205))
            screen.blit(operation_surface, ((width - operation_surface.get_width()) // 2, height - round(125 * scale)))
        hint_y = height - round(85 * scale)
        for hint_line in wrap_text(hint, small_font, width - round(80 * scale)):
            hint_surface = small_font.render(hint_line, True, (170, 175, 185))
            screen.blit(hint_surface, ((width - hint_surface.get_width()) // 2, hint_y))
            hint_y += round(28 * scale)
        pygame.display.flip()
        clock.tick(FPS)

    if process.poll() is None:
        process.terminate()
    try:
        result_file.unlink(missing_ok=True)
        progress_file.unlink(missing_ok=True)
    except Exception:
        pass
    pygame.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
