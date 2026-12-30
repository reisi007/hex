//! The Windows dictation shortcut's explicit capture state machine.
//!
//! Tracks the legal phases of one physical or command-driven capture (idle,
//! armed first tap of double-tap-only, held and recording, or locked
//! hands-free) so illegal combinations such as `locked && active` or stale
//! `pressed_at_ms` cannot be represented.

use super::{
    CallbackState, DOUBLE_TAP_WINDOW_MS, DictationFlavour, Disposition, HotkeyAction,
    WindowsHotkey, send_event,
};

/// The capture's legal states: idle (optionally holding the last release for a
/// double tap), armed on the silent first tap of double-tap-only, physically
/// held and recording, or locked hands-free.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Capture {
    Idle {
        /// The shortcut that last owned a capture (or `Normal` initially); a
        /// tap of another shortcut never counts toward its double tap.
        flavour: DictationFlavour,
        last_release_ms: Option<u32>,
    },
    /// Double-tap-only: the first tap is down and waits for the second.
    Armed { flavour: DictationFlavour },
    /// Physically held and recording.
    Held {
        flavour: DictationFlavour,
        /// When this held press began, from the hook's tick count, for Labs ›
        /// Hold through other keys.
        pressed_at_ms: u32,
        /// Releasing this press locks hands-free instead of finishing (Toggle
        /// mode, or the second tap of a double tap).
        locks_on_release: bool,
    },
    /// Hands-free recording (double-tap lock, Toggle release, or a command).
    Locked { flavour: DictationFlavour },
}

pub(super) struct CaptureState {
    pub(super) phase: Capture,
    /// Every press acts as the second tap of a double-tap: releasing it
    /// locks the capture, and the next press finishes it.
    pub(super) toggle: bool,
    /// Labs › Cancel in any mode: the cancel key discards a recording in
    /// every trigger mode, and a held one matches it by the key alone.
    pub(super) cancel_any_mode: bool,
}

impl Default for CaptureState {
    fn default() -> Self {
        Self::new(false)
    }
}

impl CaptureState {
    pub(super) fn new(toggle: bool) -> Self {
        Self {
            phase: Capture::Idle {
                flavour: DictationFlavour::Normal,
                last_release_ms: None,
            },
            toggle,
            cancel_any_mode: false,
        }
    }

    pub(super) fn set_cancel_any_mode(&mut self, enabled: bool) {
        self.cancel_any_mode = enabled;
    }

    pub(super) fn is_idle(&self) -> bool {
        matches!(self.phase, Capture::Idle { .. })
    }

    pub(super) fn is_down(&self) -> bool {
        matches!(self.phase, Capture::Armed { .. } | Capture::Held { .. })
    }

    /// Whether a capture records (held or locked hands-free): its finishing
    /// press is never held back by Labs › Dictation blacklist.
    pub(super) fn is_recording(&self) -> bool {
        matches!(self.phase, Capture::Held { .. } | Capture::Locked { .. })
    }

    /// Whether a fresh start is held back by Labs › Dictation blacklist:
    /// a listed app is in front and no capture records. Unknown reads as
    /// not blacklisted (see `app_blacklist::blacklisted`).
    pub(super) fn start_held_back(&self) -> bool {
        crate::app_blacklist::start_held_back(self.is_recording())
    }

    /// Labs › Dictation blacklist, for a would-be start: held back (and any
    /// pending double tap disarmed, so the next press elsewhere does not
    /// lock on this press's release) when a listed app is in front and no
    /// capture records, whose finishing press must still pass. Unknown
    /// reads as not blacklisted; an elevated app's input is UIPI-hidden
    /// from this hook anyway, so no press arrives to gate there either.
    pub(super) fn hold_back_start(&mut self) -> bool {
        if self.start_held_back() {
            self.disarm_pending();
            true
        } else {
            false
        }
    }

    /// Drops a pending double tap's first release, as a blacklisted start's
    /// pass-through does, so the next press elsewhere does not lock on it.
    pub(super) fn disarm_pending(&mut self) {
        if let Capture::Idle {
            last_release_ms, ..
        } = &mut self.phase
        {
            *last_release_ms = None;
        }
    }

    pub(super) fn is_locked(&self) -> bool {
        matches!(self.phase, Capture::Locked { .. })
    }

    pub(super) fn flavour(&self) -> DictationFlavour {
        match self.phase {
            Capture::Idle { flavour, .. }
            | Capture::Armed { flavour }
            | Capture::Held { flavour, .. }
            | Capture::Locked { flavour } => flavour,
        }
    }

    /// Whether another shortcut owns a capture in progress.
    pub(super) fn owned_by_other(&self, flavour: DictationFlavour) -> bool {
        self.flavour() != flavour && !self.is_idle()
    }

    /// Hands an idle capture to one shortcut; a tap of the other one never
    /// counts toward its double tap.
    pub(super) fn claim(&mut self, flavour: DictationFlavour) {
        if let Capture::Idle {
            flavour: current,
            last_release_ms,
        } = &mut self.phase
            && *current != flavour
        {
            *current = flavour;
            *last_release_ms = None;
        }
    }

    pub(super) fn press(
        &mut self,
        double_tap_enabled: bool,
        double_tap_only: bool,
        timestamp_ms: u32,
    ) -> Option<HotkeyAction> {
        match self.phase {
            Capture::Locked { flavour } => {
                self.phase = Capture::Idle {
                    flavour,
                    last_release_ms: None,
                };
                Some(HotkeyAction::Finish)
            }
            Capture::Armed { .. } | Capture::Held { .. } => None,
            Capture::Idle {
                flavour,
                last_release_ms,
            } => {
                let double_tapped = last_release_ms.is_some_and(|released| {
                    timestamp_ms.wrapping_sub(released) < DOUBLE_TAP_WINDOW_MS
                });
                let locks_on_release = self.toggle || (double_tap_enabled && double_tapped);
                if double_tap_only && !locks_on_release {
                    // Double-tap-only: the first tap arms the window silently;
                    // recording waits for the second tap.
                    self.phase = Capture::Armed { flavour };
                    return None;
                }
                self.phase = Capture::Held {
                    flavour,
                    pressed_at_ms: timestamp_ms,
                    locks_on_release,
                };
                Some(HotkeyAction::Start)
            }
        }
    }

    pub(super) fn release(
        &mut self,
        double_tap_enabled: bool,
        timestamp_ms: u32,
    ) -> Option<HotkeyAction> {
        match self.phase {
            Capture::Idle { .. } | Capture::Locked { .. } => None,
            Capture::Armed { flavour } => {
                // Releasing an armed-but-silent first tap emits nothing.
                self.phase = Capture::Idle {
                    flavour,
                    last_release_ms: double_tap_enabled.then_some(timestamp_ms),
                };
                None
            }
            Capture::Held {
                flavour,
                locks_on_release: true,
                ..
            } => {
                self.phase = Capture::Locked { flavour };
                None
            }
            Capture::Held {
                flavour,
                locks_on_release: false,
                ..
            } => {
                self.phase = Capture::Idle {
                    flavour,
                    last_release_ms: double_tap_enabled.then_some(timestamp_ms),
                };
                Some(HotkeyAction::Finish)
            }
        }
    }

    /// Whether the cancel shortcut is Hex's now: in Toggle mode or with
    /// Labs › Cancel in any mode, and only while a capture records, so the
    /// key stays with every app otherwise.
    pub(super) fn wants_cancel(&self) -> bool {
        (self.toggle || self.cancel_any_mode)
            && matches!(self.phase, Capture::Held { .. } | Capture::Locked { .. })
    }

    /// Whether a held capture takes the cancel key by its key alone, with
    /// the trigger's own modifiers still down (Labs › Cancel in any mode).
    pub(super) fn cancel_by_key(&self) -> bool {
        self.cancel_any_mode && matches!(self.phase, Capture::Held { .. })
    }

    pub(super) fn cancel(&mut self) -> Option<HotkeyAction> {
        match self.phase {
            Capture::Idle { .. } => None,
            Capture::Armed { flavour }
            | Capture::Held { flavour, .. }
            | Capture::Locked { flavour } => {
                self.phase = Capture::Idle {
                    flavour,
                    last_release_ms: None,
                };
                Some(HotkeyAction::Cancel)
            }
        }
    }
}

impl CallbackState {
    /// Dictate without processing, Labs › Terminal paste, and Labs › Second
    /// dictation: each key held, locked, and finished like the dictation
    /// key, owning the capture it starts. `None` when the key is not its
    /// trigger.
    pub(super) fn second_dictation(
        &mut self,
        vk: u32,
        is_down: bool,
        is_up: bool,
        time: u32,
        flavour: DictationFlavour,
    ) -> Option<Disposition> {
        let (trigger_vk, binding) = match flavour {
            DictationFlavour::Raw => (self.raw_trigger_vk, self.raw.as_ref()),
            DictationFlavour::TerminalPaste => {
                (self.terminal_paste_trigger_vk, self.terminal_paste.as_ref())
            }
            DictationFlavour::Second => (self.second_trigger_vk, self.second.as_ref()),
            DictationFlavour::Normal => return None,
        };
        let trigger_down = self.second_trigger_down(flavour);
        let matches = binding.is_some_and(|binding| self.holds(binding));
        let triggered = trigger_vk == Some(vk)
            && (trigger_down
                || (is_down && !self.dirty && !self.capture.owned_by_other(flavour) && matches));
        if !triggered {
            return None;
        }
        if is_down && !trigger_down && self.capture.hold_back_start() {
            return Some(Disposition::Pass);
        }
        let menu = binding.is_some_and(WindowsHotkey::holds_menu_modifier);
        let required_down = binding.is_some_and(|binding| self.holds_any_required(binding));
        // Labs › Share shortcut passes every dictation shortcut's key on to
        // the app, as it does the main trigger's (#4527).
        let shared = self.share_trigger;
        // Every swallowed key-down of the trigger masks its menu modifier's
        // release, auto-repeats included: `process_button` clears the flag on
        // each non-modifier key-down before this runs, and a held capture
        // over the repeat delay must not leak a bare Alt/Win release.
        // Dictation and Paste Last do the same before their first-press
        // checks. A shared key reached the app, so its chord is the app's.
        self.mask_release |= is_down && menu && !shared;
        if is_down && !trigger_down {
            self.set_second_trigger_down(flavour, true);
            self.capture.claim(flavour);
            let was_locked = self.capture.is_locked();
            if let Some(action) =
                self.capture
                    .press(self.double_tap_enabled, self.double_tap_only, time)
            {
                if was_locked {
                    self.dirty = true;
                }
                send_event(self, action, time);
            }
        } else if is_up && trigger_down {
            self.set_second_trigger_down(flavour, false);
            if let Some(action) = self.capture.release(self.double_tap_enabled, time) {
                send_event(self, action, time);
            }
            if self.dirty && !required_down {
                self.dirty = false;
            }
        }
        Some(if shared {
            Disposition::Pass
        } else {
            Disposition::Suppress
        })
    }

    pub(super) fn second_trigger_down(&self, flavour: DictationFlavour) -> bool {
        match flavour {
            DictationFlavour::Raw => self.raw_trigger_down,
            DictationFlavour::TerminalPaste => self.terminal_paste_trigger_down,
            DictationFlavour::Second => self.second_trigger_down,
            DictationFlavour::Normal => false,
        }
    }

    pub(super) fn set_second_trigger_down(&mut self, flavour: DictationFlavour, down: bool) {
        match flavour {
            DictationFlavour::Raw => self.raw_trigger_down = down,
            DictationFlavour::TerminalPaste => self.terminal_paste_trigger_down = down,
            DictationFlavour::Second => self.second_trigger_down = down,
            DictationFlavour::Normal => {}
        }
    }
}
