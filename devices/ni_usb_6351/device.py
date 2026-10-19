"""NiUsb6351 — threaded acquisition driver for the NI USB-6351 (X series).

Same lifecycle/callback shape as the other AeroVIS device drivers
(``connect``/``start``/``stop``/``disconnect``, ``on_status``/``on_block``,
``frame_count()``, device-owned ring buffer).

Acquisition model (real hardware)
---------------------------------
One NI-DAQmx analog-input task: hardware-timed continuous sampling into the
DAQmx input buffer, drained by a poll thread via
:class:`~nidaqmx.stream_readers.AnalogMultiChannelReader`. The task's start
trigger comes from :class:`~ni_usb_6351.config.TriggerConfig` — immediate,
digital edge on a PFI line, or analog edge on APFI0 / a scanned AI channel.
With a hardware trigger the task arms at connect and the first samples
arrive only after the edge; the driver reports the armed→triggered
transition through ``on_status``.

Analog output: a second on-demand task holds static DC levels on the
enabled AO channels (``set_ao``); ``start_ao_wave``/``stop_ao_wave`` swap
it for a hardware-timed, regenerated waveform task built from each
channel's waveform settings.

Counters (four 32-bit, ctr0–3):

* INPUT (:class:`~ni_usb_6351.config.CounterInConfig`) — frequency
  measurement or edge counting. Each enabled CI channel streams into
  the SAME ring/blocks as the AI channels (one column, held at the
  latest reading within each block), so the recorder and the freestream
  adapter treat it as an ordinary channel. A frequency channel that
  stops receiving edges reads 0.0 after ``config.ci_stale_s``.
* OUTPUT (:class:`~ni_usb_6351.config.PulseTrainConfig`) — pulse trains,
  continuous or a finite burst, via ``start_pulse``/``stop_pulse``/
  ``set_pulse``. Never started as a side effect of Connect. With
  ``sync_to_ai_start`` the train start-triggers off the AI task's own
  start trigger, phase-locking pulses to sample 0.

When ``config.force_sim`` is set, a :class:`~ni_usb_6351.emulator.SimCore`
generates the stream instead — no NI-DAQmx install, no hardware.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, List, Optional

import numpy as np

from .config import (AOChannelConfig, ChannelConfig, CounterInConfig,
                     NiDaqConfig, PulseTrainConfig)
from .datamodel import ScanRingBuffer, fields_for
from .emulator import SimCore

try:                                    # sim mode works without the module
    import nidaqmx
    from nidaqmx import stream_readers as _readers
    from nidaqmx.constants import (AcquisitionType, CountDirection, Edge,
                                   FrequencyUnits, Level, Slope)
    from nidaqmx.constants import TerminalConfiguration as _TC
    from nidaqmx.errors import DaqError
except ImportError:                     # pragma: no cover
    nidaqmx = None

    class DaqError(Exception):          # type: ignore[no-redef]
        pass

log = logging.getLogger(__name__)


#: NI USB-6351 aggregate multichannel sample-rate ceiling [S/s]
_AGGREGATE_MAX = 1_000_000


def effective_oversample(requested: int, scan_hz: float, n_channels: int,
                         aggregate_max: int = _AGGREGATE_MAX) -> int:
    """Resolve the configured oversample to what the hardware can run.

    ``requested <= 0`` means AUTO: the largest factor whose aggregate
    rate ``scan_hz * oversample * n_channels`` fits the device ceiling
    (maximum background data, averaged back down to ``scan_hz``). An
    explicit request is clamped to the same ceiling.
    """
    if scan_hz <= 0 or n_channels <= 0:
        return 1
    ceiling = max(1, int(aggregate_max // (scan_hz * n_channels)))
    if requested <= 0:
        return ceiling
    return max(1, min(int(requested), ceiling))


def _decimate(carry: Optional[np.ndarray], data: np.ndarray,
              oversample: int):
    """Mean-decimate ``data`` (n_ch, n) by ``oversample`` with a carry
    for samples that don't fill a complete group yet.

    Returns ``(out, new_carry)`` — ``out`` is (n_ch, m) averaged
    samples (m may be 0), ``new_carry`` the leftover (n_ch, k<os).
    """
    if oversample <= 1:
        return data, None
    if carry is not None and carry.size:
        data = np.concatenate([carry, data], axis=1)
    n = data.shape[1]
    m = n // oversample
    if m == 0:
        return data[:, :0], data
    used = m * oversample
    out = data[:, :used].reshape(data.shape[0], m, oversample).mean(axis=2)
    new_carry = data[:, used:] if used < n else None
    return out, new_carry


def _scan_order(chans):
    """Task scan order: the enabled channels, with Excitation converted LAST.

    F16_Val LSWT, 2026-10-16/19: after the Pdiff transducer swap, Pdiff swings
    3.4 V air-on (it was 0.84 V). Even with the absorber re-read, the residual
    ghost of that step trails through Aft_Pitch (+14 uV/V = 0.63 lb Fz), then
    AftYaw, FwdPitch and FwdYaw, air-on only. DAQmx converts channels in the
    order they are added, not by ai number, so no spare input is needed: put
    the constant Excitation readback (ai6) between Pdiff (ai7) and the wrap
    to ai0. Pdiff's ghost then lands on a 5 V channel (~20 ppm, negligible
    in the ratiometric bridges), and Excitation's own ghost on ai0 is the
    same air-on and air-off, so the tare removes it. Every row is still
    mapped by name downstream, so recorded files are unchanged in layout.
    """
    exc = [c for c in chans if c.name == "Excitation" and not c.balance]
    return [c for c in chans if c not in exc] + exc


def _ghost_estimate(rows: np.ndarray, pairs) -> Dict[str, float]:
    """Mean mux-settling residual per guarded channel [V].

    Each guarded channel is converted twice back-to-back; the absorber
    read minus the kept read of the SAME channel in the SAME scan is a
    direct, live measurement of the surviving ghost — ~0 when the
    front end settles, the coupling amplitude when it does not.
    """
    return {name: float(np.mean(rows[a] - rows[k]))
            for a, k, name in pairs}


def _terminal_const(terminal: str):
    """Map a config terminal string to the nidaqmx enum (version-safe)."""
    names = {"DIFF": ("DIFF", "DIFFERENTIAL"),
             "RSE": ("RSE",), "NRSE": ("NRSE",)}
    for attr in names.get(terminal, ()):
        if hasattr(_TC, attr):
            return getattr(_TC, attr)
    raise ValueError(f"Unknown terminal configuration {terminal!r}")


class NiUsb6351:
    """Threaded NI USB-6351 analog I/O driver."""

    def __init__(self, config: Optional[NiDaqConfig] = None):
        self.config = config or NiDaqConfig()

        self.on_block: Optional[Callable[[Dict[str, np.ndarray]], None]] = None
        self.on_status: Optional[Callable[[str], None]] = None

        self.ring: Optional[ScanRingBuffer] = None
        self.actual_hz: float = 0.0

        self._connected = False
        self._running = False
        self._sim = False
        self._scan_total = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # hardware state
        self._task = None                       # AI task
        self._reader = None
        self._ao_task = None                    # static (on-demand) AO task
        self._ao_wave_task = None               # clocked waveform AO task
        self._chans: List[ChannelConfig] = []
        self._ao_chans: List[AOChannelConfig] = []
        self._triggered = False                 # first samples seen

        # counters
        self._ci_chans: List[CounterInConfig] = []
        self._co_chans: List[PulseTrainConfig] = []
        self._ci_tasks: Dict[str, object] = {}     # name -> CI task
        self._co_tasks: Dict[str, object] = {}     # name -> running CO task
        self._ci_raw: Dict[str, float] = {}        # latest RAW measurement
        self._ci_seen: Dict[str, float] = {}       # last-update monotonic
        self._sim_edge_count: Dict[str, float] = {}

        # sim state
        self._core: Optional[SimCore] = None

        # software tare (volts subtracted per balance channel)
        self._tare: Dict[str, float] = {}

        # oversample-decimation state (hardware path)
        self._oversample = 1
        self._carry: Optional[np.ndarray] = None
        # task-row layout (hardware path): rows read from the task vs
        # the rows that are real channels (mux-settle absorbers dropped)
        self._n_rows = 0
        self._keep_rows: Optional[np.ndarray] = None
        # live ghost monitor: (absorber_row, kept_row, name) per guarded
        # channel and the latest absorber-minus-kept residual [V]
        self._ghost_pairs: list = []
        self._ghost_v: Dict[str, float] = {}

    # ── public state ─────────────────────────────────────────────────────
    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def running(self) -> bool:
        return self._running

    @property
    def sim_mode(self) -> bool:
        return self._sim

    @property
    def waiting_for_trigger(self) -> bool:
        """Armed with a hardware trigger and no samples received yet."""
        return (self._connected and not self._triggered and
                self.config.trigger.mode != "immediate")

    @property
    def oversample_actual(self) -> int:
        """The oversample factor actually running (resolved at connect)."""
        return self._oversample

    @property
    def settle_ghost_v(self) -> Dict[str, float]:
        """Live mux-ghost residual per guarded channel [V] — the
        absorber read minus the kept read of the same channel. ~0 when
        the front end settles; the coupling amplitude when it doesn't.
        Empty in sim or with mux_settle_reread off."""
        return dict(self._ghost_v)

    @property
    def tare_values(self) -> Dict[str, float]:
        """The active software tare (volts per balance channel).

        The published/recorded ``<name>_V`` stream is tare-SUBTRACTED,
        so hosts must stamp this into run metadata for reproducibility
        (raw = recorded + tare)."""
        return dict(self._tare)

    @property
    def ao_wave_running(self) -> bool:
        return self._ao_wave_task is not None

    def frame_count(self) -> int:
        return self._scan_total

    def channel_names(self) -> List[str]:
        return [c.name for c in self._chans]

    def ao_names(self) -> List[str]:
        return [c.name for c in self._ao_chans]

    def ci_names(self) -> List[str]:
        return [c.name for c in self._ci_chans]

    def co_names(self) -> List[str]:
        return [c.name for c in self._co_chans]

    def ci_values(self) -> Dict[str, float]:
        """Latest ENGINEERING value per counter-input channel."""
        return {c.name: c.to_eng(self._ci_raw.get(c.name, 0.0))
                for c in self._ci_chans}

    def pulse_running(self, name: str) -> bool:
        if self._sim:
            return name in self._co_tasks
        return self._co_tasks.get(name) is not None

    def latest(self) -> Optional[Dict[str, float]]:
        return self.ring.latest() if self.ring is not None else None

    # ── balance layout (Force ↔ Moment) ──────────────────────────────────
    def set_balance_config(self, balance_config: str) -> Dict[str, str]:
        """Switch the balance layout on the (possibly live) device.

        Delegates the four-bridge RENAME to the config, then keeps the
        running device coherent: the cached channel specs are the SAME
        objects the config renamed, and the ring-buffer field keys +
        software-tare keys are remapped in place so the poll/sim loop and
        drain keep working without a reconnect. Returns the applied
        ``{old_name: new_name}`` bridge map.
        """
        renames = self.config.set_balance_config(balance_config)
        if not renames:
            return renames
        field_map: Dict[str, str] = {}
        for old, new in renames.items():
            field_map[old] = new
            field_map[f"{old}_V"] = f"{new}_V"
        if self.ring is not None:
            self.ring.rename_fields(field_map)
        for old, new in renames.items():
            if old in self._tare:
                self._tare[new] = self._tare.pop(old)
        self._status(f"Balance layout → {balance_config} "
                     f"({', '.join(f'{o}→{n}' for o, n in renames.items())})")
        return renames

    # ── software tare ────────────────────────────────────────────────────
    def tare(self, seconds: float = 0.5) -> Dict[str, float]:
        """Zero the balance channels on their current mean (software tare)."""
        if self.ring is None:
            return {}
        n = max(10, int(seconds * max(self.actual_hz, 10.0)))
        tail = self.ring.tail(n)
        for ch in self._chans:
            if ch.balance and tail["t"].size:
                prior = self._tare.get(ch.name, 0.0)
                self._tare[ch.name] = prior + float(
                    np.mean(tail[f"{ch.name}_V"]))
        self._status(f"Tared {len(self._tare)} channels over {seconds:.1f} s")
        return dict(self._tare)

    def clear_tare(self) -> None:
        self._tare = {}
        self._status("Tare cleared")

    # ── lifecycle ────────────────────────────────────────────────────────
    def connect(self) -> None:
        if self._connected:
            return
        self._stop.clear()
        self._scan_total = 0
        self._triggered = False
        self._carry = None
        self._chans = _scan_order(self.config.enabled_channels())
        self._ao_chans = self.config.enabled_ao_channels()
        self._ci_chans = self.config.enabled_ci_channels()
        self._co_chans = self.config.enabled_co_channels()
        self._ci_raw = {c.name: 0.0 for c in self._ci_chans}
        self._ci_seen = {}
        self._sim_edge_count = {c.name: 0.0 for c in self._ci_chans}
        if not self._chans:
            raise RuntimeError("No enabled channels configured")
        clash = ({c.name for c in self._ci_chans}
                 & {c.name for c in self._chans})
        if clash:
            raise RuntimeError(f"counter channel name(s) collide with AI "
                               f"channels: {sorted(clash)}")
        self.ring = ScanRingBuffer(fields_for(
            [c.name for c in self._chans]
            + [c.name for c in self._ci_chans]))

        if self.config.force_sim:
            self._sim = True
            self._core = SimCore(self._chans)
            self._oversample = 1            # sim generates at scan_hz
            self.actual_hz = self.config.scan_hz
            self._thread = threading.Thread(target=self._sim_loop,
                                            name="ni6351-sim", daemon=True)
            self._thread.start()
            self._connected = True
            self._status("Simulation mode — synthetic signals")
            return

        if nidaqmx is None:
            raise RuntimeError(
                "nidaqmx is not installed — pip install nidaqmx "
                "(or run with force_sim)")
        self._sim = False
        self._open_hardware()
        self._thread = threading.Thread(target=self._poll_loop,
                                        name="ni6351-poll", daemon=True)
        self._thread.start()
        self._connected = True
        trig = self.config.trigger
        if trig.mode == "immediate":
            extra = (f" ({self._oversample}× oversampled)"
                     if self._oversample > 1 else "")
            self._status(f"Acquiring '{self.config.device_name}' at "
                         f"{self.actual_hz:.1f} Hz × "
                         f"{len(self._chans)} channels{extra}")
        else:
            self._status(f"Armed at {self.actual_hz:.1f} Hz — waiting for "
                         f"{trig.mode.replace('_', ' ')} on {trig.source}")

    def _scan_list(self):
        """The physical scan order incl. mux-settle absorber re-reads.

        Field-found on the F16_Val LSWT run (2026-08-05): a high-voltage
        channel followed in the WRAPPED scan order by a ±0.1/0.2 V
        bridge leaves a settling ghost on the bridge — Pdiff (0.84 V on
        AI7) coupled -65 dB into Aft_Pitch (AI0, next in the wrap),
        i.e. a +0.45 mV air-on-only offset = phantom 5 lb Fz. The fix
        is a sacrificial duplicate read of the victim channel: the
        first conversion absorbs the ghost and is DISCARDED, the second
        is clean and published. Costs one mux slot per boundary.

        Returns ``[(ChannelConfig, keep)]`` — ``keep=False`` rows are
        dropped in the poll loop before decimation/publishing.
        """
        chans = self._chans
        scan = []
        guard = bool(getattr(self.config, "mux_settle_reread", True))
        for i, ch in enumerate(chans):
            prev = chans[i - 1]              # i=0 wraps to the last channel
            if (guard and len(chans) > 1 and ch.native_range <= 0.2
                    and prev.native_range >= 1.0):
                scan.append((ch, False))     # ghost absorber (discarded)
            scan.append((ch, True))
        return scan

    def _open_hardware(self) -> None:
        cfg = self.config
        dev = cfg.device_name
        try:
            self._task = nidaqmx.Task(f"ni6351-ai-{dev}")
            scan = self._scan_list()
            for ch, keep in scan:
                r = ch.native_range
                self._task.ai_channels.add_ai_voltage_chan(
                    f"{dev}/{ch.physical}",
                    # DAQmx forbids a leading underscore in virtual
                    # channel names — 'settle_' prefix, not '_settle_'
                    name_to_assign_to_channel=(
                        ch.name if keep else f"settle_{ch.name}"),
                    terminal_config=_terminal_const(ch.terminal),
                    min_val=-r, max_val=r)
            self._n_rows = len(scan)
            self._keep_rows = np.array(
                [j for j, (_c, keep) in enumerate(scan) if keep])
            self._ghost_pairs = [(j, j + 1, scan[j + 1][0].name)
                                 for j, (_c, keep) in enumerate(scan)
                                 if not keep]
            self._ghost_v = {}
            if self._n_rows > len(self._chans):
                self._status(f"Mux settle guard: "
                             f"{self._n_rows - len(self._chans)} absorber "
                             f"re-read(s) in the scan list")
            # oversample: ADC at scan_hz*oversample, averaged back down
            # to scan_hz in the poll loop (sqrt(N) noise gain + AA).
            # Budgeted on TASK rows (incl. absorbers), not channels.
            req = int(getattr(cfg, "oversample", 1))
            n_rows = self._n_rows
            self._oversample = effective_oversample(req, cfg.scan_hz,
                                                    n_rows)
            hw_rate = cfg.scan_hz * self._oversample
            if req <= 0:
                self._status(
                    f"Auto-oversample {self._oversample}x — ADC at "
                    f"{hw_rate * n_rows / 1e3:.0f} kS/s aggregate, "
                    f"averaged to {cfg.scan_hz:.0f} Hz for the data of "
                    f"record")
            elif self._oversample != req:
                self._status(f"Oversample reduced to "
                             f"{self._oversample}x to respect the "
                             f"device aggregate rate")
            buf_samps = max(int(cfg.buffer_seconds * hw_rate), 1000)
            self._task.timing.cfg_samp_clk_timing(
                rate=hw_rate,
                sample_mode=AcquisitionType.CONTINUOUS,
                samps_per_chan=buf_samps)
            try:
                # spread the AI convert clock evenly across the scan
                # interval — maximum mux settling for the range steps
                # that remain (DAQmx may otherwise burst conversions)
                self._task.timing.ai_conv_rate = hw_rate * n_rows
            except Exception as exc:                   # noqa: BLE001
                log.debug("ai_conv_rate not applied: %s", exc)
            # actual_hz is the DELIVERED rate — ring timestamps, tare
            # windows, monitors and the recorder all consume this
            self.actual_hz = float(
                self._task.timing.samp_clk_rate) / self._oversample
            self._configure_trigger(self._task)
            self._reader = _readers.AnalogMultiChannelReader(
                self._task.in_stream)
            self._task.start()
            self._open_ao()
            self._open_ci()
        except Exception:
            self._close_hardware()
            raise

    def _configure_trigger(self, task) -> None:
        """Apply the configured AI start trigger to the task."""
        trig = self.config.trigger
        dev = self.config.device_name
        if trig.mode == "immediate":
            return
        if trig.mode == "digital_edge":
            edge = Edge.RISING if trig.edge == "rising" else Edge.FALLING
            task.triggers.start_trigger.cfg_dig_edge_start_trig(
                self._resolve_terminal(trig.source), trigger_edge=edge)
            return
        if trig.mode == "analog_edge":
            slope = (Slope.RISING if trig.edge == "rising"
                     else Slope.FALLING)
            src = trig.source
            if src.lower().startswith("ai"):
                # analog edge on a scanned AI channel: DAQmx wants the
                # VIRTUAL channel name of a channel in the task
                match = [c for c in self._chans if c.physical == src.lower()]
                if not match:
                    raise RuntimeError(
                        f"Analog trigger source {src} is not an enabled "
                        f"channel")
                src = match[0].name
            else:
                src = f"/{dev}/{src}"
            task.triggers.start_trigger.cfg_anlg_edge_start_trig(
                src, trigger_slope=slope, trigger_level=trig.level_v)
            return
        raise ValueError(f"Unknown trigger mode {trig.mode!r}")

    def _resolve_terminal(self, source: str) -> str:
        """'PFI0' → '/Dev2/PFI0'; pass fully-qualified terminals through."""
        if source.startswith("/"):
            return source
        return f"/{self.config.device_name}/{source}"

    # ── analog output ────────────────────────────────────────────────────
    def _open_ao(self) -> None:
        """Create the static AO task and drive the configured levels."""
        if not self._ao_chans:
            return
        dev = self.config.device_name
        self._ao_task = nidaqmx.Task(f"ni6351-ao-{dev}")
        for ch in self._ao_chans:
            self._ao_task.ao_channels.add_ao_voltage_chan(
                f"{dev}/{ch.physical}",
                name_to_assign_to_channel=f"ao_{ch.name}",
                min_val=ch.v_min, max_val=ch.v_max)
        self._write_static_ao()

    def _write_static_ao(self) -> None:
        vals = [ch.clamp(ch.static_v) for ch in self._ao_chans]
        data = vals[0] if len(vals) == 1 else vals
        self._ao_task.write(data, auto_start=True)

    def set_ao(self, name: str, volts: float) -> float:
        """Set a static DC level on one AO channel; returns the value sent.

        While a waveform is running the new level is stored in the config
        and applied when the waveform stops.
        """
        match = [c for c in self._ao_chans if c.name == name]
        if not match:
            raise ValueError(f"Unknown/disabled AO channel {name!r}")
        ch = match[0]
        ch.static_v = ch.clamp(volts)
        if self._sim or not self._connected:
            self._status(f"AO {name} = {ch.static_v:+.3f} V (sim)")
            return ch.static_v
        if self._ao_wave_task is not None:
            self._status(f"AO {name} = {ch.static_v:+.3f} V "
                         f"(deferred — waveform running)")
            return ch.static_v
        self._write_static_ao()
        self._status(f"AO {name} = {ch.static_v:+.3f} V")
        return ch.static_v

    def start_ao_wave(self) -> None:
        """Swap the static AO task for a regenerated waveform task.

        Each enabled AO channel plays its configured waveform (``none``
        holds the static level). Waveform frequencies snap to an integer
        number of cycles in the 1 s regeneration buffer so the loop point
        is seamless.
        """
        if self._sim or not self._connected:
            self._status("AO waveform started (sim)")
            return
        if not self._ao_chans:
            raise RuntimeError("No enabled AO channels")
        if self._ao_wave_task is not None:
            return
        cfg = self.config
        dev = cfg.device_name
        rate = float(cfg.ao_update_hz)
        n = max(int(round(rate)), 2)            # 1 s buffer
        t = np.arange(n) / rate
        rows = []
        descs = []
        for ch in self._ao_chans:
            f = max(1.0, round(ch.freq_hz))     # integer cycles per buffer
            phase = 2 * np.pi * f * t
            if ch.waveform == "sine":
                w = ch.offset_v + ch.amplitude_v * np.sin(phase)
            elif ch.waveform == "square":
                w = ch.offset_v + ch.amplitude_v * np.sign(np.sin(phase))
            elif ch.waveform == "triangle":
                w = ch.offset_v + ch.amplitude_v * (
                    2 / np.pi * np.arcsin(np.sin(phase)))
            else:                               # "none" → hold static level
                w = np.full(n, ch.static_v)
            rows.append(np.clip(w, ch.v_min, ch.v_max))
            descs.append(f"{ch.name}:{ch.waveform}"
                         + (f"@{f:.0f}Hz" if ch.waveform != "none" else ""))
        if self._ao_task is not None:
            self._ao_task.close()
            self._ao_task = None
        try:
            task = nidaqmx.Task(f"ni6351-ao-wave-{dev}")
            for ch in self._ao_chans:
                task.ao_channels.add_ao_voltage_chan(
                    f"{dev}/{ch.physical}",
                    min_val=ch.v_min, max_val=ch.v_max)
            task.timing.cfg_samp_clk_timing(
                rate=rate, sample_mode=AcquisitionType.CONTINUOUS,
                samps_per_chan=n)
            data = rows[0] if len(rows) == 1 else np.vstack(rows)
            task.write(data, auto_start=False)
            task.start()
        except Exception:
            try:
                task.close()
            except Exception:
                pass
            self._open_ao()                     # restore static levels
            raise
        self._ao_wave_task = task
        self._status(f"AO waveform running at {rate:.0f} S/s "
                     f"({', '.join(descs)})")

    def stop_ao_wave(self) -> None:
        """Stop the waveform and restore the static DC levels."""
        if self._ao_wave_task is None:
            if self._sim:
                self._status("AO waveform stopped (sim)")
            return
        try:
            self._ao_wave_task.stop()
        finally:
            self._ao_wave_task.close()
            self._ao_wave_task = None
        self._open_ao()
        self._status("AO waveform stopped — static levels restored")

    def zero_ao(self) -> None:
        """Drive all enabled AO channels to 0 V (stops any waveform)."""
        for ch in self._ao_chans:
            ch.static_v = 0.0
        if self._sim or not self._connected:
            self._status("AO zeroed (sim)")
            return
        if self._ao_wave_task is not None:
            self.stop_ao_wave()
        if self._ao_task is not None:
            self._write_static_ao()
        self._status("AO zeroed")

    # ── counter input ────────────────────────────────────────────────────
    def _open_ci(self) -> None:
        """One DAQmx task per enabled counter-input channel.

        frequency: implicit-timed continuous measurement — one sample
        arrives per input PERIOD, so the poll loop reads whatever is
        available and keeps the newest. edge_count: software-timed —
        the poll loop reads the scalar count on demand.
        """
        dev = self.config.device_name
        for ch in self._ci_chans:
            edge = Edge.RISING if ch.edge == "rising" else Edge.FALLING
            task = nidaqmx.Task(f"ni6351-ci-{ch.name}-{dev}")
            try:
                if ch.mode == "frequency":
                    ci = task.ci_channels.add_ci_freq_chan(
                        f"{dev}/{ch.physical}",
                        min_val=max(ch.min_hz, 0.1), max_val=ch.max_hz,
                        units=FrequencyUnits.HZ, edge=edge)
                    ci.ci_freq_term = f"/{dev}/{ch.source_terminal}"
                    task.timing.cfg_implicit_timing(
                        sample_mode=AcquisitionType.CONTINUOUS,
                        samps_per_chan=1000)
                else:                              # edge_count
                    ci = task.ci_channels.add_ci_count_edges_chan(
                        f"{dev}/{ch.physical}", edge=edge,
                        initial_count=0,
                        count_direction=CountDirection.COUNT_UP)
                    ci.ci_count_edges_term = f"/{dev}/{ch.source_terminal}"
                task.start()
            except Exception:
                try:
                    task.close()
                except Exception:                  # noqa: BLE001
                    pass
                raise
            self._ci_tasks[ch.name] = task
            self._status(f"Counter {ch.name}: {ch.mode} on "
                         f"{ch.physical} ({ch.source_terminal})")

    def _poll_ci(self) -> None:
        """Refresh the latest raw value per CI channel (hardware path)."""
        now = time.monotonic()
        stale = max(float(getattr(self.config, "ci_stale_s", 2.0)), 0.1)
        for ch in self._ci_chans:
            task = self._ci_tasks.get(ch.name)
            if task is None:
                continue
            try:
                if ch.mode == "frequency":
                    avail = task.in_stream.avail_samp_per_chan
                    if avail > 0:
                        samples = task.read(
                            number_of_samples_per_channel=avail)
                        if not isinstance(samples, list):
                            samples = [samples]
                        if samples:
                            self._ci_raw[ch.name] = float(samples[-1])
                            self._ci_seen[ch.name] = now
                    elif (now - self._ci_seen.get(ch.name, now)
                            > stale):
                        # no edges for a while: the shaft stopped —
                        # holding the last speed forever would lie
                        self._ci_raw[ch.name] = 0.0
                else:                              # edge_count: on demand
                    self._ci_raw[ch.name] = float(task.read())
                    self._ci_seen[ch.name] = now
            except DaqError as exc:
                self._status(f"Counter {ch.name} read failed: {exc}")

    def _sim_ci_tick(self, t: float) -> None:
        """Synthetic counter behaviour for the sim loop.

        frequency: a slowly wandering source (about 500 Hz) so plots
        and readouts visibly live; edge_count integrates it.
        """
        import math
        hz = 500.0 + 50.0 * math.sin(2 * math.pi * 0.05 * t)
        dt = self.config.poll_ms / 1000.0
        for ch in self._ci_chans:
            if ch.mode == "frequency":
                self._ci_raw[ch.name] = hz
            else:
                self._sim_edge_count[ch.name] += hz * dt
                self._ci_raw[ch.name] = float(
                    int(self._sim_edge_count[ch.name]))

    def _ci_columns(self, block: Dict[str, np.ndarray], n: int) -> None:
        """Append the counter channels to an outgoing block.

        Held constant at the latest reading within the block — the same
        publication shape as any slow instrument resampled onto the AI
        time base. ``name`` and ``name_V`` both carry the ENGINEERING
        value: a counter's scale (pulses/rev) is a fixed sensor
        property, so the engineering value IS the data of record —
        deliberately unlike the bridge volts.
        """
        for ch in self._ci_chans:
            eng = ch.to_eng(self._ci_raw.get(ch.name, 0.0))
            col = np.full(n, eng)
            block[ch.name] = col
            block[f"{ch.name}_V"] = col.copy()

    def reset_counter(self, name: str) -> None:
        """Zero an edge_count channel (task restart re-arms at 0)."""
        ch = next((c for c in self._ci_chans if c.name == name), None)
        if ch is None or ch.mode != "edge_count":
            raise ValueError(f"{name} is not an edge_count channel")
        self._ci_raw[name] = 0.0
        self._sim_edge_count[name] = 0.0
        task = self._ci_tasks.get(name)
        if task is not None:
            task.stop()
            task.start()
        self._status(f"Counter {name} reset to 0")

    # ── counter output (pulse trains) ────────────────────────────────────
    def _co_config(self, name: str) -> PulseTrainConfig:
        ch = next((c for c in self._co_chans if c.name == name), None)
        if ch is None:
            raise ValueError(f"no enabled pulse train named {name!r}")
        return ch

    def start_pulse(self, name: str) -> None:
        """Start a pulse train from its current config.

        Continuous (``n_pulses=0``) runs until stop_pulse; a finite
        burst emits its pulses and the task idles (stop_pulse cleans
        up). With ``sync_to_ai_start`` the train arms and fires on the
        AI task's start trigger instead of immediately.
        """
        ch = self._co_config(name)
        if self.pulse_running(name):
            self.stop_pulse(name)
        if not (0.0 < ch.duty < 1.0):
            raise ValueError(f"{name}: duty must be inside (0, 1)")
        if self._sim:
            self._co_tasks[name] = True
            self._status(self._pulse_msg(ch) + " (sim)")
            return
        dev = self.config.device_name
        idle = Level.LOW if ch.idle_state == "low" else Level.HIGH
        task = nidaqmx.Task(f"ni6351-co-{ch.name}-{dev}")
        try:
            co = task.co_channels.add_co_pulse_chan_freq(
                f"{dev}/{ch.physical}", units=FrequencyUnits.HZ,
                idle_state=idle, freq=ch.freq_hz, duty_cycle=ch.duty)
            if ch.terminal:
                co.co_pulse_term = f"/{dev}/{ch.terminal}"
            if ch.n_pulses > 0:
                task.timing.cfg_implicit_timing(
                    sample_mode=AcquisitionType.FINITE,
                    samps_per_chan=ch.n_pulses)
            else:
                task.timing.cfg_implicit_timing(
                    sample_mode=AcquisitionType.CONTINUOUS)
            if ch.sync_to_ai_start:
                task.triggers.start_trigger.cfg_dig_edge_start_trig(
                    f"/{dev}/ai/StartTrigger")
            task.start()
        except Exception:
            try:
                task.close()
            except Exception:                          # noqa: BLE001
                pass
            raise
        self._co_tasks[name] = task
        self._status(self._pulse_msg(ch))

    @staticmethod
    def _pulse_msg(ch: PulseTrainConfig) -> str:
        span = (f"{ch.n_pulses} pulses" if ch.n_pulses > 0
                else "continuous")
        sync = " — armed on AI start trigger" if ch.sync_to_ai_start else ""
        return (f"Pulse {ch.name}: {ch.freq_hz:g} Hz, "
                f"{ch.duty * 100:.0f}% duty, {span} on "
                f"{ch.physical} ({ch.out_terminal}){sync}")

    def stop_pulse(self, name: str) -> None:
        task = self._co_tasks.pop(name, None)
        if task is None:
            return
        if not self._sim:
            for op in (task.stop, task.close):
                try:
                    op()
                except Exception:                      # noqa: BLE001
                    pass
        self._status(f"Pulse {name}: stopped")

    def stop_all_pulses(self) -> None:
        for name in list(self._co_tasks):
            self.stop_pulse(name)

    def set_pulse(self, name: str, freq_hz: Optional[float] = None,
                  duty: Optional[float] = None) -> None:
        """Retune a train's frequency/duty; restarts it if running."""
        ch = self._co_config(name)
        if freq_hz is not None:
            if freq_hz <= 0:
                raise ValueError(f"{name}: frequency must be positive")
            ch.freq_hz = float(freq_hz)
        if duty is not None:
            if not (0.0 < duty < 1.0):
                raise ValueError(f"{name}: duty must be inside (0, 1)")
            ch.duty = float(duty)
        if self.pulse_running(name):
            self.start_pulse(name)                     # stop + restart

    # ── lifecycle (cont.) ────────────────────────────────────────────────
    def disconnect(self) -> None:
        if not self._connected:
            return
        self._running = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if not self._sim:
            self._close_hardware()
        else:
            self._co_tasks.clear()
        self._connected = False
        self._sim = False
        self._status("Disconnected")

    def _close_hardware(self) -> None:
        for tasks in (self._co_tasks, self._ci_tasks):
            for task in tasks.values():
                if task is None or task is True:
                    continue
                for op in (task.stop, task.close):
                    try:
                        op()
                    except Exception:                  # noqa: BLE001
                        pass
            tasks.clear()
        for attr in ("_ao_wave_task", "_ao_task", "_task"):
            task = getattr(self, attr)
            if task is not None:
                for op in (task.stop, task.close):
                    try:
                        op()
                    except Exception:
                        pass
            setattr(self, attr, None)
        self._reader = None

    def start(self) -> None:
        if not self._connected:
            raise RuntimeError("connect() before start()")
        self._running = True
        self._status("Publishing")

    def stop(self) -> None:
        self._running = False
        self._status("Idle")

    # ── poll loop (real hardware) ────────────────────────────────────────
    def _poll_loop(self) -> None:
        assert self._task is not None and self._reader is not None
        n_ch = self._n_rows or len(self._chans)   # TASK rows incl absorbers
        period = self.config.poll_ms / 1000.0
        t0_wall = 0.0
        recoveries = 0

        while not self._stop.is_set():
            try:
                avail = self._task.in_stream.avail_samp_per_chan
                if avail <= 0:
                    self._stop.wait(period)
                    continue
                data = np.empty((n_ch, avail), dtype=np.float64)
                got = self._reader.read_many_sample(
                    data, number_of_samples_per_channel=avail, timeout=2.0)
            except DaqError as exc:
                # input buffer overflow or a transient fault: recover by
                # restarting the task rather than killing acquisition
                recoveries += 1
                code = getattr(exc, "error_code", None) or exc
                if recoveries > 5:
                    self._status(f"Read failed repeatedly ({code}) — "
                                 f"stopping acquisition")
                    break
                self._status(f"Read fault — restarting task "
                             f"(recovery {recoveries}/5)")
                if not self._rearm():
                    break
                self._stop.wait(period)
                continue
            if got <= 0:
                self._stop.wait(period)
                continue
            if not self._triggered:
                self._triggered = True
                if self.config.trigger.mode != "immediate":
                    self._status("Trigger received — acquiring")
                t0_wall = time.time() - got / (self.actual_hz *
                                               self._oversample)
            rows = data[:, :got]
            if self._keep_rows is not None and self._keep_rows.size != n_ch:
                # the absorber reads are a live measurement of the
                # surviving mux ghost before they are dropped
                self._ghost_v = _ghost_estimate(rows, self._ghost_pairs)
                rows = rows[self._keep_rows]      # drop absorber re-reads
            out, self._carry = _decimate(self._carry, rows,
                                         self._oversample)
            m = out.shape[1]
            if m == 0:
                self._stop.wait(period)
                continue
            t = t0_wall + (self._scan_total + np.arange(m)) / self.actual_hz
            self._publish(t, out)
            self._stop.wait(period)

    def _rearm(self) -> bool:
        """Recover a faulted/overflowed AI task: stop → start.

        Returns False if recovery itself fails (caller should give up).
        """
        try:
            self._task.stop()
            self._task.start()
            self._triggered = self.config.trigger.mode == "immediate"
            self._carry = None      # sample stream is discontinuous now
            return True
        except DaqError as exc:
            self._status(f"Re-arm failed: {exc}")
            return False

    def _publish(self, t: np.ndarray, volts2d: np.ndarray) -> None:
        block: Dict[str, np.ndarray] = {"t": t}
        for i, ch in enumerate(self._chans):
            volts = volts2d[i] - self._tare.get(ch.name, 0.0)
            block[f"{ch.name}_V"] = volts
            block[ch.name] = ch.volts_to_eng(volts)
        if self._ci_chans:
            self._poll_ci()
            self._ci_columns(block, len(t))
        self._emit(block, len(t))

    # ── sim loop ─────────────────────────────────────────────────────────
    def _sim_loop(self) -> None:
        assert self._core is not None
        dt = 1.0 / self.config.scan_hz
        period = self.config.poll_ms / 1000.0
        t0_wall = time.time()
        emitted = 0
        while not self._stop.is_set():
            due = int((time.time() - t0_wall) * self.config.scan_hz)
            n = due - emitted
            if n > 0:
                rel_t0 = emitted * dt
                volts = self._core.block(rel_t0, n, dt)
                block: Dict[str, np.ndarray] = {
                    "t": t0_wall + rel_t0 + np.arange(n) * dt}
                for ch in self._chans:
                    v = volts[ch.name] - self._tare.get(ch.name, 0.0)
                    block[f"{ch.name}_V"] = v
                    block[ch.name] = ch.volts_to_eng(v)
                if self._ci_chans:
                    self._sim_ci_tick(rel_t0)
                    self._ci_columns(block, n)
                emitted = due
                self._emit(block, n)
            self._stop.wait(period)

    def _emit(self, block: Dict[str, np.ndarray], n: int) -> None:
        self._scan_total += n
        if self.ring is not None:
            self.ring.push_block(block)
        if self._running and self.on_block:
            self.on_block(block)

    # ── helpers ──────────────────────────────────────────────────────────
    def _status(self, msg: str) -> None:
        log.info(msg)
        if self.on_status:
            self.on_status(msg)
