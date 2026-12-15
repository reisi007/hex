//! Labs › Dictation blacklist: in the chosen apps the dictation shortcut
//! does nothing, so its key reaches the app untouched; dictation works as
//! usual everywhere else, and a dictation already recording is never
//! cancelled.
//!
//! The taps, hooks, and listeners read [`blacklisted`], a cached atomic, on
//! every key: they never ask the OS who is in front per key event. A watcher
//! keeps the cache current while the lab is on — an `NSWorkspace` activation
//! observation where the main thread can register one (the pattern in
//! `audio::system_idle`), backed by a short poll of the frontmost app, which
//! also seeds the cache when the lab turns on. Hex itself is never
//! blacklisted: the frontmost read reports no other app while Hex is
//! frontmost, and an unknown app never matches. Unknown therefore always
//! fails open to normal dictation: on Windows that is an elevated app whose
//! process Hex cannot read (UIPI keeps its input from the hooks too, so the
//! press never arrives either way), and on Linux a desktop that reports no
//! focused app (GNOME and KDE on Wayland), where modes also fall back to
//! the global settings.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Once, RwLock};
use std::thread;
use std::time::Duration;

/// How often the watcher re-reads the frontmost app while it runs. The
/// activation observation usually lands first; the poll only has to catch
/// what it missed, so a quarter second keeps both cheap.
const POLL: Duration = Duration::from_millis(250);

/// The published blacklist while the lab is on (empty: nowhere); `None`
/// while it is off. Mirrors the labs payload `reconcile` is handed, so the
/// watcher never reads settings or the labs bank.
static APPS: RwLock<Option<Vec<String>>> = RwLock::new(None);

/// Whether the app in front is blacklisted right now. Lock-free, because
/// the tap asks it for every key it passes through.
static BLACKLISTED: AtomicBool = AtomicBool::new(false);

/// Starts the watcher thread once per process.
static WATCHER_STARTED: Once = Once::new();

/// Whether the frontmost app is blacklisted, as the watcher last read it.
pub fn blacklisted() -> bool {
    BLACKLISTED.load(Ordering::Acquire)
}

/// Whether a dictation shortcut capture is recording, as macOS's listener
/// last published it ([`note_dictation_recording`]). macOS's Caps Lock and
/// microphone-key taps read it with [`blacklisted`]: a finish press of a
/// capture started elsewhere must reach the listener from a blacklisted app,
/// while a start there must not. Windows and Linux gate finishes from their
/// own hook/state-machine capture state, so only macOS keeps this mirror.
/// Lock-free, like [`blacklisted`].
#[cfg(target_os = "macos")]
static RECORDING: AtomicBool = AtomicBool::new(false);

/// Whether a dictation shortcut capture is recording right now, as macOS's
/// listener last published it.
#[cfg(target_os = "macos")]
pub fn dictation_recording() -> bool {
    RECORDING.load(Ordering::Acquire)
}

/// Publishes macOS's listener recording state for its taps. Called once per
/// listener pass; the listener's own checks stay authoritative for starts,
/// so a pass-old value only ever delays a finish by one press at worst.
#[cfg(target_os = "macos")]
pub(crate) fn note_dictation_recording(recording: bool) {
    RECORDING.store(recording, Ordering::Release);
}

/// Whether `apps` names the app `application`/`bundle_name`, matched as a
/// Mode's application does (either name counts). An empty list blacklists
/// nothing, and an unknown app — both names `None`, which is also what the
/// frontmost read reports for Hex itself — never matches.
pub fn matches(apps: &[String], application: Option<&str>, bundle_name: Option<&str>) -> bool {
    if apps.is_empty() {
        return false;
    }
    let context = crate::dictation::context::ContextSnapshot {
        application: application.map(str::to_owned),
        bundle_name: bundle_name.map(str::to_owned),
        ..Default::default()
    };
    apps.iter().any(|app| context.application_is(app))
}

/// Whether a fresh dictation start is held back: the app in front is
/// blacklisted and no capture is already recording, whose finish must never
/// be held back. The pure form behind the taps' reads, so the finish-passes
/// rule is testable without the watcher.
pub(crate) fn start_held_back_when(blacklisted: bool, recording: bool) -> bool {
    blacklisted && !recording
}

/// [`start_held_back_when`] with this process's cached reads.
pub fn start_held_back(recording: bool) -> bool {
    start_held_back_when(blacklisted(), recording)
}

/// Sets the cached read for a test that drives the Windows hook's own gate,
/// whose decisions read it directly as the taps do. Nextest runs each test
/// in its own process; a threaded test must still put the cache back before
/// it asserts. (Linux's gate takes the read as a parameter instead.)
#[cfg(all(test, target_os = "windows"))]
pub(crate) fn set_blacklisted_for_test(blacklisted: bool) {
    BLACKLISTED.store(blacklisted, Ordering::Release);
}

/// Whether a dictation-kind `action` must not start a capture while the app
/// in front is blacklisted. Only a start is blocked: finishes and cancels of
/// a capture already under way pass, as do the non-dictation actions
/// (Paste Last, model switch, meeting) the same machines carry.
#[cfg(target_os = "macos")]
pub(crate) fn blocks_start(blacklisted: bool, action: crate::suppression::HotkeyAction) -> bool {
    blacklisted && action == crate::suppression::HotkeyAction::Start
}

/// Reconciles the watcher with the published list: seeds the cache from the
/// app in front and starts the watcher while the lab is on; while it is off
/// nothing is blacklisted and the cache reads clear.
pub(crate) fn reconcile(apps: Option<Vec<String>>) {
    let on = apps.is_some();
    *APPS.write().unwrap_or_else(|error| error.into_inner()) = apps;
    if !on {
        BLACKLISTED.store(false, Ordering::Release);
        return;
    }
    refresh();
    ensure_watcher();
}

/// Re-reads the frontmost app against the published list and stores the
/// answer. Runs off the tap and listener threads (the watcher, the
/// activation observation, and `reconcile`), never per key event.
fn refresh() {
    let apps = APPS
        .read()
        .unwrap_or_else(|error| error.into_inner())
        .clone();
    let Some(apps) = apps else {
        BLACKLISTED.store(false, Ordering::Release);
        return;
    };
    // No apps chosen blacklists nowhere: stay clear without asking the OS
    // who is in front, on the poll and the activation observation alike.
    if apps.is_empty() {
        BLACKLISTED.store(false, Ordering::Release);
        return;
    }
    let blacklisted = frontmost_other().is_some_and(|(application, bundle_name)| {
        matches(&apps, Some(&application), bundle_name.as_deref())
    });
    BLACKLISTED.store(blacklisted, Ordering::Release);
}

/// The frontmost app other than Hex, as `(application, bundle_name)`;
/// `None` for Hex itself, for no app, and for an app Hex cannot identify,
/// which then reads as not blacklisted. Windows names it by its executable
/// stem and Linux by the focused window's application (the process name on
/// X11, the `.desktop` entry's executable on Wayland compositors with the
/// foreign-toplevel protocol), the names their application pickers save.
fn frontmost_other() -> Option<(String, Option<String>)> {
    #[cfg(target_os = "macos")]
    {
        crate::dictation::context::frontmost_other_application()
    }
    #[cfg(target_os = "windows")]
    {
        crate::windows::app::foreground_other_process_stem().map(|stem| (stem, None))
    }
    #[cfg(target_os = "linux")]
    {
        crate::linux::context::focused_application().map(|app| (app, None))
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
    {
        None
    }
}

/// Starts the watcher thread and, where the main thread can register it,
/// the activation observation. Both live for the process: with the lab off
/// the thread only re-reads the cleared cache each poll.
fn ensure_watcher() {
    WATCHER_STARTED.call_once(|| {
        thread::spawn(|| {
            loop {
                thread::sleep(POLL);
                refresh();
            }
        });
    });
    #[cfg(target_os = "macos")]
    observe_activation();
}

/// Registers the `NSWorkspaceDidActivateApplicationNotification` observer
/// once, on the main thread whose run loop delivers it; retries on a later
/// reconcile while registration is still outstanding. The poll covers any
/// activation the observation misses.
#[cfg(target_os = "macos")]
fn observe_activation() {
    use std::ptr::NonNull;

    use block2::RcBlock;
    use objc2::MainThreadMarker;
    use objc2_app_kit::{NSWorkspace, NSWorkspaceDidActivateApplicationNotification};
    use objc2_foundation::NSNotification;

    static REGISTERED: AtomicBool = AtomicBool::new(false);
    if REGISTERED.swap(true, Ordering::AcqRel) {
        return;
    }
    if MainThreadMarker::new().is_none() {
        REGISTERED.store(false, Ordering::Release);
        return;
    }
    let center = NSWorkspace::sharedWorkspace().notificationCenter();
    let block = RcBlock::new(move |_: NonNull<NSNotification>| refresh());
    // SAFETY: the workspace's center keeps the observer until it is
    // removed, and it never is; the block only stores an atomic.
    let observer = unsafe {
        center.addObserverForName_object_queue_usingBlock(
            Some(NSWorkspaceDidActivateApplicationNotification),
            None,
            None,
            &block,
        )
    };
    // The center holds its own reference; this one lives as long as the
    // process, like the registration.
    std::mem::forget(observer);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_empty_list_blacklists_nowhere() {
        assert!(!matches(&[], None, None));
        assert!(!matches(&[], Some("Slack"), None));
        assert!(!matches(&[], Some("Slack"), Some("Slack")));
    }

    #[test]
    fn a_listed_app_matches_by_its_name_or_its_bundle_name() {
        let apps = ["Slack".to_owned(), "Messages.app".to_owned()];
        assert!(matches(&apps, Some("Slack"), None));
        assert!(matches(&apps, Some("messages"), None));
        assert!(!matches(&apps, Some("Notes"), None));
    }

    /// The picker saves Finder's name (`Rex Beta.app`), while the running
    /// app calls itself `Rex`: either name matches.
    #[test]
    fn a_picked_app_matches_under_its_finder_name_or_its_own() {
        let picked = ["Rex Beta".to_owned()];
        assert!(matches(&picked, Some("Rex"), Some("Rex Beta")));
        assert!(!matches(&picked, Some("Rex"), None));
        let typed = ["Rex".to_owned()];
        assert!(matches(&typed, Some("Rex"), Some("Rex Beta")));
        assert!(!matches(&typed, Some("Rex Nightly"), Some("Rex Beta")));
    }

    #[test]
    fn an_unknown_app_never_matches() {
        let apps = ["Slack".to_owned()];
        assert!(!matches(&apps, None, None), "no names read, no match");
        assert!(!matches(&apps, None, Some("Notes")));
    }

    /// While Hex is frontmost the frontmost read reports no other app, so
    /// neither name is there to match: Hex itself is never blacklisted,
    /// even with its own name listed.
    #[test]
    fn hex_itself_never_matches() {
        let apps = ["Hex".to_owned()];
        assert!(!matches(&apps, None, None));
    }

    /// Windows names the app in front by its executable stem and Linux by
    /// its process or `.desktop` executable — the names their pickers save —
    /// so the same list matches there, and an app Hex cannot identify (an
    /// elevated Windows window it cannot read, a Wayland desktop that
    /// reports no focused app) never matches: unknown fails open.
    #[test]
    fn a_windows_stem_or_linux_process_name_matches_the_picked_name() {
        let apps = ["chrome".to_owned(), "code".to_owned()];
        assert!(matches(&apps, Some("chrome"), None));
        assert!(matches(&apps, Some("code"), None));
        assert!(matches(&apps, Some("Code"), None));
        assert!(!matches(&apps, Some("firefox"), None));
        assert!(!matches(&apps, None, None), "unknown fails open");
    }

    /// The taps' rule (Caps Lock press/edge, microphone key): in a listed
    /// app a start is held back, but the finish press of a capture already
    /// recording passes, and unlisted apps never hold anything back.
    #[test]
    fn a_start_is_held_back_while_blacklisted_but_a_finish_passes() {
        assert!(start_held_back_when(true, false), "a start is held back");
        assert!(
            !start_held_back_when(true, true),
            "a Caps Lock or Toggle finish press passes while recording"
        );
        assert!(!start_held_back_when(false, false));
        assert!(!start_held_back_when(false, true));
    }

    /// The microphone-key tap folds the blacklist into `MicrophoneKey::take`'s
    /// paused argument through the same predicate: Toggle mode's finish
    /// press (a fresh press, not a held release) still reaches the listener
    /// while a listed app is frontmost and a capture records, and a start
    /// there passes to macOS untouched.
    #[test]
    fn the_microphone_key_finishes_while_blacklisted_but_never_starts() {
        use crate::app_settings::{MICROPHONE_KEY_CODE, MicrophoneKey, MicrophoneKeyTap};

        // The tap's paused argument with Pause Hex not suspended.
        let paused_when =
            |blacklisted: bool, recording: bool| start_held_back_when(blacklisted, recording);
        let mut key = MicrophoneKey::default();
        assert_eq!(
            key.take(
                MICROPHONE_KEY_CODE,
                true,
                true,
                paused_when(true, false),
                false,
                true,
            ),
            MicrophoneKeyTap::Pass,
            "blacklisted and idle, the mic key is not Hex's"
        );
        assert_eq!(
            key.take(
                MICROPHONE_KEY_CODE,
                true,
                true,
                paused_when(true, true),
                false,
                true,
            ),
            MicrophoneKeyTap::Listener { down: true },
            "blacklisted but recording, the Toggle finish press is taken"
        );
        assert_eq!(
            key.take(
                MICROPHONE_KEY_CODE,
                false,
                true,
                paused_when(true, true),
                false,
                false,
            ),
            MicrophoneKeyTap::Listener { down: false },
            "and its release follows it"
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn only_a_start_is_blocked() {
        use crate::suppression::{DiscardCause, HotkeyAction};

        assert!(blocks_start(true, HotkeyAction::Start));
        assert!(!blocks_start(false, HotkeyAction::Start));
        for action in [
            HotkeyAction::Finish,
            HotkeyAction::Discard(DiscardCause::Key),
            HotkeyAction::Cancel,
            HotkeyAction::CancelShortcut,
            HotkeyAction::PasteLast,
            HotkeyAction::ModelSwitch,
            HotkeyAction::Meeting,
        ] {
            assert!(!blocks_start(true, action), "{action:?} is no start");
        }
    }
}
