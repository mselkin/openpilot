from __future__ import annotations

import math
import logging
# from bisect import bisect_right
# from pathlib import Path
# from tempfile import TemporaryDirectory
from PIL import Image
import time
import pyray as rl
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.widgets import Widget
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.starpilot.common.experimental_state import (
  CEStatus,
  next_manual_ce_status,
  sync_manual_ce_state,
)


BRAKE_WHEEL_COLOR = rl.Color(255, 0, 0, 255)
ACCEL_WHEEL_COLOR = rl.Color(22, 127, 64, 255)
BRAKE_ACCEL_THRESHOLD = 0.25
COMMAND_ACCEL_THRESHOLD = 0.05
# Stopped on the brake while disengaged, pedalPressed's noEntry chatters and engageable flips
# many times a second; the button only follows it once it has held this long.
ENGAGEABLE_SETTLE_SECONDS = 0.5


def get_wheel_tint(brake_pressed: bool, mode_tint: rl.Color | None, pedal_feedback_enabled: bool,
                   brake_lights: bool = False, acceleration: float = 0.0,
                   gas_pressed: bool = False, commanded_accel: float = 0.0,
                   commanded_gas: float = 0.0) -> rl.Color | None:
  if not pedal_feedback_enabled:
    return mode_tint

  braking = brake_pressed or brake_lights or acceleration < -BRAKE_ACCEL_THRESHOLD or \
    commanded_accel < -COMMAND_ACCEL_THRESHOLD
  accelerating = gas_pressed or acceleration > BRAKE_ACCEL_THRESHOLD or \
    commanded_accel > COMMAND_ACCEL_THRESHOLD or commanded_gas > COMMAND_ACCEL_THRESHOLD
  if braking:
    return BRAKE_WHEEL_COLOR
  if accelerating:
    return ACCEL_WHEEL_COLOR
  return mode_tint

class AnimatedTexture:
  """Lazy GIF playback using a single reusable GPU texture."""

  from concurrent.futures import ThreadPoolExecutor
  _executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="gif-decode"
  )

  def __init__(self, path: str, size: int):
    self._path = path
    self._size = int(size)
    self._gif = None
    self._texture = None
    self._future = None
    self._next_at = 0.0
    self._failed = False

  def _decode_next(self):
    # Decode on the worker thread.
    if self._gif is None:
      self._gif = Image.open(self._path)
    else:
      try:
        self._gif.seek(self._gif.tell() + 1)
      except EOFError:
        self._gif.seek(0)

    duration = max(
      0.02,
      (self._gif.info.get("duration") or 100) / 1000.0
    )

    frame = self._gif.convert("RGBA")
    frame.thumbnail(
      (self._size, self._size),
      Image.Resampling.LANCZOS
    )

    canvas = Image.new(
      "RGBA", (self._size, self._size)
    )

    canvas.paste(
      frame,
      ((self._size - frame.width) // 2,
       (self._size - frame.height) // 2)
    )

    return canvas.tobytes(), duration

  def current_texture(self) -> rl.Texture:
    # Create one GPU texture when first displayed.
    if self._texture is None:
      image = rl.gen_image_color(
        self._size, self._size, rl.BLANK
      )

      try:
        self._texture = rl.load_texture_from_image(image)
      finally:
        rl.unload_image(image)

      rl.set_texture_filter(
        self._texture,
        rl.TextureFilter.TEXTURE_FILTER_BILINEAR
      )

      rl.set_texture_wrap(
        self._texture,
        rl.TextureWrap.TEXTURE_WRAP_CLAMP
      )

    now = time.monotonic()

    if not self._failed:
      try:
        if (
          self._future is not None
          and self._future.done()
          and now >= self._next_at
        ):
          pixels, duration = self._future.result()
          self._future = None

          rl.update_texture(
            self._texture,
            rl.ffi.cast("void *", rl.ffi.from_buffer(pixels))
          )

          self._next_at = now + duration

        # Decode only one upcoming frame.
        if self._future is None:
          self._future = self._executor.submit(
            self._decode_next
          )

      except Exception:
        self._failed = True
        self._future = None

        if self._gif is not None:
          self._gif.close()
          self._gif = None

        logging.getLogger(__name__).exception(
          "GIF playback failed: %s", self._path
        )

    return self._texture



class ExpButton(Widget):
  # A dark outline traced around the experimental icon on a colored background, so the orange
  # atom doesn't blend into the orange circle: (offset px, alpha) per ring of silhouettes.
  ICON_OUTLINE: tuple[tuple[float, int], ...] = ()
  ICON_OUTLINE_DIRECTIONS = tuple((math.cos(math.radians(a)), math.sin(math.radians(a))) for a in range(0, 360, 30))

  def __init__(self, button_size: int, icon_size: int):
    super().__init__()
    self._params = ui_state.ui_params
    self._experimental_mode: bool = False
    self._engageable: bool = False
    self._engageable_raw: bool | None = None  # the last engageable read; None before the first
    self._engageable_since = 0.0

    # State hold mechanism
    self._hold_duration = 2.0  # seconds
    self._held_mode: bool | None = None
    self._hold_end_time: float | None = None

    self._white_color: rl.Color = rl.Color(255, 255, 255, 255)
    self._black_bg: rl.Color = rl.Color(0, 0, 0, 166)
    self.wheel_tint: rl.Color | None = None
    self._txt_wheel: rl.Texture = gui_app.texture('icons/chffr_wheel.png', icon_size, icon_size)
    self._txt_exp = AnimatedTexture('/data/openpilot/starpilot/assets/other_images/experimental_mode_icon.gif', icon_size)

    self._txt_chill = AnimatedTexture('/data/openpilot/starpilot/assets/other_images/chill_mode_icon.gif', icon_size)
    self._txt_stop = gui_app.texture('/data/openpilot/starpilot/assets/other_images/stop_sign.png', icon_size, icon_size)
    self._txt_light = AnimatedTexture('/data/openpilot/starpilot/assets/other_images/light_icon.gif', icon_size)
    self._txt_force_stop = gui_app.texture('/data/openpilot/starpilot/assets/other_images/force_stop.png', icon_size, icon_size)
    self._txt_curve = AnimatedTexture('/data/openpilot/starpilot/assets/other_images/curve_icon.gif', icon_size)
    # self._txt_curve = gui_app.texture('/data/openpilot/starpilot/assets/other_images/turn_icon.gif', icon_size, icon_size)
    self._txt_lead = AnimatedTexture('/data/openpilot/starpilot/assets/other_images/lead_icon.gif', icon_size)

    self._rect = rl.Rectangle(0, 0, button_size, button_size)

    self._steer_angle_filter = FirstOrderFilter(0.0, 0.1, 1 / gui_app.target_fps)
    self._bg_colors = {
      "disengaged": rl.Color(0, 0, 0, 166),
      "switchback": rl.Color(0x8b, 0x6c, 0xc5, 255),
      "aol": rl.Color(0x0a, 0xba, 0xb5, 255),
      "cem_disabled": rl.Color(0xff, 0xff, 0x00, 255),
      "experimental": rl.Color(0xda, 0x6f, 0x25, 255),
      "traffic": rl.Color(0xc9, 0x22, 0x31, 255),
    }
    self._bg_color = self._black_bg

    # Visibility controlled by HideSteeringWheel toggle
    self.set_visible(lambda: not (ui_state.starpilot_toggles.get("hide_steering_wheel", False) or
                                  self._params.get_bool("HideSteeringWheel")))

  def set_rect(self, rect: rl.Rectangle) -> None:
    self._rect.x, self._rect.y = rect.x, rect.y

  def _update_state(self) -> None:
    selfdrive_state = ui_state.sm["selfdriveState"]
    self._experimental_mode = selfdrive_state.experimentalMode
    engaged = selfdrive_state.enabled or ui_state.always_on_lateral_active
    self._engageable = engaged or self._settled_engageable(selfdrive_state.engageable, time.monotonic())

    # Smooth steering angle for rotating wheel
    car_state = ui_state.sm["carState"]
    self._steer_angle_filter.update(car_state.steeringAngleDeg)

    # Determine background color based on engagement state
    simple_mode = ui_state.starpilot_toggles.get("simple_mode", False)
    if simple_mode or self.is_pressed or not self._engageable:
      self._bg_color = self._bg_colors["disengaged"]
    elif ui_state.switchback_mode_enabled:
      self._bg_color = self._bg_colors["switchback"]
    elif ui_state.always_on_lateral_active:
      self._bg_color = self._bg_colors["aol"]
    elif ui_state.conditional_status == 1:
      self._bg_color = self._bg_colors["cem_disabled"]
    elif self._held_or_actual_mode():
      self._bg_color = self._bg_colors["experimental"]
    elif ui_state.traffic_mode_enabled:
      self._bg_color = self._bg_colors["traffic"]
    else:
      self._bg_color = self._bg_colors["disengaged"]

  def _settled_engageable(self, engageable: bool, now: float) -> bool:
    """engageable once it has stopped changing for ENGAGEABLE_SETTLE_SECONDS; until then, what was shown."""
    if self._engageable_raw is None:
      self._engageable_raw, self._engageable_since = engageable, now
      return engageable
    if engageable != self._engageable_raw:
      self._engageable_raw = engageable
      self._engageable_since = now
    if now - self._engageable_since >= ENGAGEABLE_SETTLE_SECONDS:
      return engageable
    return self._engageable

  def _handle_mouse_release(self, _):
    super()._handle_mouse_release(_)
    if self._is_toggle_allowed():
      if self._params.get_bool("ConditionalExperimental"):
        current_status = ui_state.params_memory.get_int("CEStatus", default=CEStatus["OFF"])
        override_value = next_manual_ce_status(current_status, self._experimental_mode)
        # Through live_params so the cached CEStatus the UI draws from updates this frame.
        ui_state.live_params.put_int("CEStatus", override_value)
        sync_manual_ce_state(self._params, override_value)
        self._held_mode = None
        self._hold_end_time = None
      else:
        new_mode = not self._experimental_mode
        self._params.put_bool("ExperimentalMode", new_mode)

        # Hold new state temporarily
        self._held_mode = new_mode
        self._hold_end_time = time.monotonic() + self._hold_duration

  def _render(self, rect: rl.Rectangle) -> None:
    center_x = int(self._rect.x + self._rect.width // 2)
    center_y = int(self._rect.y + self._rect.height // 2)

    self._white_color.a = 180 if self.is_pressed or not self._engageable else 255

    exp_mode = self._held_or_actual_mode()
    # texture = self._txt_exp if exp_mode else self._txt_wheel
    texture = self._txt_wheel

    color = self._white_color
    tint = None
    car_state = ui_state.sm["carState"]
    car_control = ui_state.sm["carControl"] if getattr(ui_state.sm, "valid", {}).get("carControl", False) else None
    actuators = getattr(car_control, "actuators", None)
    long_active = bool(getattr(car_control, "longActive", False))
    starpilot_car_state = ui_state.sm["starpilotCarState"] if getattr(ui_state.sm, "valid", {}).get("starpilotCarState", False) else None
    pedal_feedback_enabled = self._params.get_bool("PedalsOnUI") or self._params.get_bool("ShowBrakeStatus")
    wheel_tint = get_wheel_tint(
      getattr(car_state, "brakePressed", False) or getattr(car_state, "regenBraking", False),
      self.wheel_tint,
      pedal_feedback_enabled,
      getattr(starpilot_car_state, "brakeLights", False),
      getattr(car_state, "aEgo", 0.0),
      getattr(car_state, "gasPressed", False),
      getattr(actuators, "accel", 0.0) if long_active else 0.0,
      getattr(actuators, "gas", 0.0) if long_active else 0.0,
    )
    if wheel_tint is not None:
      tint = rl.Color(wheel_tint.r, wheel_tint.g, wheel_tint.b, self._white_color.a)

    rl.draw_circle(center_x, center_y, self._rect.width / 2, self._bg_color)
    # if tint is not None:
      # if exp_mode:
    #  if texture != self._txt_wheel:
        # The experimental icon is already colored, so show the lateral mode
        # around it instead of obscuring the icon with a texture tint.
    #    radius = self._rect.width / 2
    #    rl.draw_ring(rl.Vector2(center_x, center_y), radius - 8, radius, 0, 360, 0, tint)
    #  else:
    #    color = tint
    if tint is not None:
      color = tint

    # rotating_wheel = ui_state.starpilot_toggles.get("rotating_wheel", False) or self._params.get_bool("RotatingWheel")
    # if texture == self._txt_wheel and rotating_wheel:
    #   source_rect = rl.Rectangle(0, 0, texture.width, texture.height)
    #   dest_rect = rl.Rectangle(center_x, center_y, texture.width, texture.height)
    #   origin = rl.Vector2(texture.width / 2, texture.height / 2)
    #   rl.draw_texture_pro(texture, source_rect, dest_rect, origin, -self._steer_angle_filter.x, color)
    # else:
    #   position = rl.Vector2(center_x - texture.width / 2, center_y - texture.height / 2)
    #   if exp_mode and self._bg_color is not self._bg_colors["disengaged"]:
    #     for offset, alpha in self.ICON_OUTLINE:
    #       shadow = rl.Color(0, 0, 0, alpha)
    #       for dx, dy in self.ICON_OUTLINE_DIRECTIONS:
    #         rl.draw_texture_ex(texture, rl.Vector2(position.x + dx * offset, position.y + dy * offset), 0.0, 1.0, shadow)
    #   rl.draw_texture_ex(texture, position, 0.0, 1.0, color)

    rotating_wheel = ui_state.starpilot_toggles.get("rotating_wheel", False) or self._params.get_bool("RotatingWheel")
    if texture == self._txt_wheel and rotating_wheel:
      source_rect = rl.Rectangle(0, 0, texture.width, texture.height)
      dest_rect = rl.Rectangle(center_x, center_y, texture.width, texture.height)
      origin = rl.Vector2(texture.width / 2, texture.height / 2)
      rl.draw_texture_pro(texture, source_rect, dest_rect, origin, -self._steer_angle_filter.x, color)
    else:
      position = rl.Vector2(
        center_x - texture.width / 2,
        center_y - texture.height / 2
      )
      rl.draw_texture_ex(texture, position, 0.0, 1.0, color)
      
    self._draw_status_icon(center_x, center_y, exp_mode)

  def _draw_status_icon(self, center_x, center_y, exp_mode):

    # Default icon based on current driving mode
    texture = self._txt_exp if exp_mode else self._txt_chill

    if ui_state.sm.valid.get("starpilotPlan", False):
      plan = ui_state.sm["starpilotPlan"]

      forcing_stop = getattr(plan, "forcingStop", False)
      red_light = getattr(plan, "redLight", False)
      stopped_behind_lead = (
        ui_state.sm.valid.get("carState", False)
        and ui_state.sm.valid.get("radarState", False)
        and ui_state.sm["carState"].standstill
        and ui_state.sm["radarState"].leadOne.status
      )

      if forcing_stop and not red_light:
        texture = self._txt_force_stop
      elif red_light and exp_mode:
        texture = self._txt_light
      elif stopped_behind_lead:
        texture = self._txt_lead
      elif plan.cscControllingSpeed:
        texture = self._txt_curve
        
    # Position to the left of the steering wheel
    gap = 15
    radius = self._rect.width / 2

    icon_x = center_x - self._rect.width - gap
    icon_y = center_y

    # Circular background
    # rl.draw_circle(
    #   int(icon_x),
    #   int(icon_y),
    #   radius,
    #   self._black_bg
    # )

    # Resolve animated GIFs to their current frame; PNGs remain unchanged.
    if isinstance(texture, AnimatedTexture):
      texture = texture.current_texture()

    # Centre the selected texture
    position = rl.Vector2(
      icon_x - texture.width / 2,
      icon_y - texture.height / 2
    )

    # Preserve original icon colours
    rl.draw_texture_ex(
      texture, position, 0.0, 1.0, rl.WHITE
    )

  
  def _held_or_actual_mode(self):
    now = time.monotonic()
    if self._hold_end_time and now < self._hold_end_time:
      return self._held_mode

    if self._hold_end_time and now >= self._hold_end_time:
      self._hold_end_time = self._held_mode = None

    return self._experimental_mode

  def _is_toggle_allowed(self):
    if self._params.get_bool("SafeMode"):
      return False

    if not self._params.get_bool("ExperimentalModeConfirmed"):
      return False

    # Mirror exp mode toggle using persistent car params
    return ui_state.experimental_mode_available
