//! Labs › Dictation blacklist on X11: letting the dictation grabs go while
//! a listed app is in front, and taking them back when it clears. Splitting
//! this from `x11.rs` keeps that file's size; the grabs themselves, their
//! records, and their drop are still `X11Grabs`'s.

use super::x11::X11Grabs;
use super::*;

impl X11Grabs<'_> {
    /// Releases every dictation-kind grab (main, raw, terminal-paste,
    /// second), keeping their records to take them again. The other
    /// shortcuts' grabs stay: Paste Last, model switch, and meeting still
    /// work in a blacklisted app, as do Annotate and typed text.
    pub(super) fn release_dictation(&mut self) -> Result<()> {
        for grab in &self.keys {
            if grab.shortcut.flavour().is_none() {
                continue;
            }
            for modifiers in grab.variants {
                if grab.mouse {
                    self.connection
                        .ungrab_button(ButtonIndex::from(grab.code), self.root, modifiers)?
                        .check()?;
                } else {
                    self.connection
                        .ungrab_key(grab.code, self.root, modifiers)?
                        .check()?;
                }
            }
        }
        self.connection.flush()?;
        self.dictation_grabbed = false;
        Ok(())
    }

    /// Takes back the grabs [`Self::release_dictation`] let go.
    pub(super) fn grab_dictation(&mut self) -> Result<()> {
        for grab in &self.keys {
            if grab.shortcut.flavour().is_none() {
                continue;
            }
            if grab.mouse {
                for modifiers in grab.variants {
                    self.connection
                        .grab_button(
                            false,
                            self.root,
                            EventMask::BUTTON_PRESS | EventMask::BUTTON_RELEASE,
                            GrabMode::ASYNC,
                            GrabMode::ASYNC,
                            x11rb::NONE,
                            x11rb::NONE,
                            ButtonIndex::from(grab.code),
                            modifiers,
                        )?
                        .check()?;
                }
            } else {
                super::x11::grab_variants(self.connection, self.root, grab.code, &grab.variants)?;
            }
        }
        self.connection.flush()?;
        self.dictation_grabbed = true;
        Ok(())
    }
}
