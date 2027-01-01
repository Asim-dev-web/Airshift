# Airshift

Chrome clicks can use an optional control ID from the current screenshot or ordinary coordinates. Both text and Live use the same Windows accessibility scan. An ID selects the measured center. If the hit test finds another label, the model gets feedback and can use the latest view. A visible dismissal button is a hint and never triggers an automatic click.

Airshift offers a short reference to the latest relevant turn. Completed requests expire after one minute. Clarifications and interrupted requests expire after four minutes. Gemini identifies new instructions, follow-ups and corrections in its normal action response. A recognized refusal clears conversation memory. Audio classified as background is discarded from that memory.

Airshift is a Windows desktop assistant. The WPF bar controls a Python session that sends the current screen and your typed or spoken request to Gemini, executes input sequentially and checks subsequent screenshots.

## Start a session

1. Double-click **Launch Airshift.cmd** on a 64-bit Windows PC with Python 3.11 or newer, the Windows .NET Framework 4.x compiler and Chrome. The launcher sets up a private Python environment and builds the WPF application. Close an existing Airshift session before relaunching.
2. Enter a Gemini API key or set `GEMINI_API_KEY` before launch. **Show** reveals the key until the setup window loses focus. The key and model edits last for this session. Start opens the floating bar. The first model request checks the key with Google.
3. Drag the Airshift symbol to position the compact bar on your primary monitor. You can ask Airshift to open a website while Chrome is closed. If the bar still has focus after submission, Airshift can plan an app launch without capturing the bar or typing into it. For work in an existing window, Airshift tries to restore that window first.
4. In **Aa** (text), try “Open Chrome and search for the James Webb telescope.” Follow up with “Click the first result.” For hands-free use, click the microphone and wait for **Listening**. In a noisy room, hold **Shift** while clicking it for Manual mode. Choose **Aa** to turn off microphone input. Hover over the status for a full reply or open **Activity** to see earlier replies.
5. Inspect the target, text or URL when prompted. **Allow once** permits a single action. **Decline and stop** cancels it. An approval expires after 60 seconds. Review your choices under **Auto-permissions → Customize** before starting.
6. Press **F8** or click **Stop** to drop a task, silence output and turn off the microphone. Already completed actions remain in effect. A new typed or spoken command interrupts the current request and carries recent context into the next one. **Activity → Clear context** starts fresh and keeps your input mode. The gear ends the session and returns to setup.

## Voice controls

Use the speaker button in Voice mode to mute Airshift's replies. It leaves the microphone on, and written answers stay in Activity. The choice lasts until you close Airshift.

**Auto** learns the room level while idle, requires stronger speech to interrupt a running task and uses the foreground volume to detect pauses over background audio. It starts a request after detecting sustained speech. Loud nearby conversation can still trigger a request, interrupt work and send audio and screenshots before Gemini classifies it. Very soft commands can be missed, particularly at startup. The meter shows local input activity. Each request includes a short audio lead-in. Pause for about a second to finish speaking. The microphone stays ready for follow-ups while Airshift acts. Speak a correction or follow-up to interrupt the current task. Automatic detection pauses while Airshift plays a spoken reply and briefly afterward to avoid picking up its own voice. **F8** stops a task immediately.

**Manual** is useful for long pauses, quiet voices or background conversations. Click **Record** to start streaming audio and screen frames to Gemini, speak, then click **Finish** to let Airshift act. A manual command can replace a running task. Click the **Auto** or **Manual** button to switch modes. Switching during speech discards the unfinished request locally. Audio already streamed cannot be recalled. Neither mode can tell speakers apart.

## Auto-permissions

The dashboard lets you choose **Allow**, **Ask** or **Block** for each category before Start. Changes apply to both voice and text, including fallback models. Use the gear to stop and review settings. Closing the app resets the choices. The activity log shows automatic website decisions.

| Preset | What happens |
| --- | --- |
| Ask first | Reviews all listed actions individually. |
| Everyday | Allows ordinary window controls, public HTTPS homepages, recognizable search fields, profile selection, playback controls, blank Notepad tabs and requested Downloads videos. Chat still asks. |
| Trusted chat (default) | Adds automatic typing and sending of simple messages on the exact chat domains listed below. |
| Block all listed | Stops the task when a listed action is requested. Screen observation, link inspection, pointing and scrolling in Chrome stay available. |

**Trusted chat** starts with `gemini.google.com` and `claude.ai`. Check the editable list before starting. To review just the final send, set **Type chat messages** to Allow and **Send chat messages** to Ask. To restrict other operations, set **Sensitive or unknown** to Block. Saving a file and launching a code editor still require review.

Trust is scoped to the active conversation on that site, including signed-in and private windows. Subdomains require their own entries. Any conversation on a trusted site can receive model-written messages. Only trust sites and conversations where this is acceptable. Automatic actions may still be mistaken. Websites control their labels and can attach unexpected behavior to a field or button.

For automatic typing, Airshift checks the active Chrome document, input role, field label and empty value. For Enter or a recognized Send button, it also checks the exact recorded text, field, page and window. The one-use record is discarded after a submission attempt or intervening input. Unrelated Enter presses, suspicious content, links with query parameters and unrecognized buttons fall back to the sensitive or unknown rule. Some sites hide their input labels or contents, so automatic recognition can fail. The rules are local and do not let the model grant itself access. They control actions independently of screenshot and audio sharing.

**Page clicks** is enabled in Everyday and Trusted chat. It lets Airshift follow HTTPS results and click identified page controls, including recent items and language options. Detected deletion requests go to Sensitive or unknown. Websites can mislabel controls. Automatic clicks can change data, make purchases or trigger a deletion that Airshift cannot identify. Use Ask first on sensitive sites. Unidentified areas, unverified pages, direct address entry and dedicated controls such as chat sends retain their own checks.

**Profiles** covers named viewer tiles. **Browsing controls** covers menus, pagination and playback. Airshift checks a named control before and after hover and again before clicking, so changing video pixels alone need not interrupt a click.

## Browser controls and privacy

Try “Open Chrome in Incognito and go to YouTube.” Gemini decides how to achieve the goal from the latest screen, request and prior results. It can launch a blank Chrome tab, use the mouse and keyboard, maximize the active window or propose a complete HTTPS address. Airshift opens an approved address in the active tab. The Open websites rule covers plain HTTPS homepages and simple entry paths on trusted chat sites. Check the destination and the browser mode before approving other links.

Both text and Live can request individual keys or combinations supported by PyAutoGUI on Windows. Examples include Ctrl+C, Ctrl+V, Alt+Tab, Win+E and F2. The Windows and tabs preference covers shortcuts. With no foreground application, Airshift can use Windows-key commands and app switching. F8 stays reserved for Stop. System-reserved keys and elevated windows may ignore automated input.

Mouse actions support left, middle and right buttons, multiple clicks, modifiers, timed holds, drags, absolute or cursor-relative movement and both wheel axes. Holds are scoped to one gesture and released on interruption. Total programmed hold time is limited to five seconds. Use single actions for submissions and destructive changes. Delete, Backspace, known deletion gestures and drops onto a recognized Recycle Bin require review. Application-specific shortcuts may have effects Airshift cannot identify. Ctrl+C and Ctrl+V use the actual Windows clipboard, so pasted content can become visible in screenshots.

 Airshift can report whether Chrome's Incognito badge is visible. The model interprets this observation and decides how to proceed. It can make mistakes. Incognito windows still appear in screenshots shared with Gemini.

To carry a link between sites, Gemini can request `remember_link` on the source page. Airshift compares the active Chrome document and address bar, then provides a task-local reference such as `{{link1}}`, a title and a hostname. The reference survives tab changes and model switches within the request. Airshift substitutes the address when composing the message, without touching the Windows clipboard. Sending is a separate action. Screenshots may still show the URL. Common authentication and signed addresses are excluded from this helper.

For “Maximize this window and search for whales,” the model chooses each step, including where to search. A request to find or compare items can use screenshots, links or both. The local engine validates inputs, handles permissions, blocks repeats and honors Stop.

## Notes and local videos

A blank Notepad request opens a fresh, unsaved tab. An empty `write_note` request uses the same operation as opening a blank editor. Ask for a count in a Notepad tab to create an unsaved note. Airshift checks the executable, foreground editor and blank contents, then reads the text back. A request to save a file uses the separate file rule.

If a local search misses, Gemini can switch to File Explorer and use visible folders, double-clicks and right-click menus. Airshift limits the media helper to two attempts per request and stops searching when it has matches. If the files are ambiguous, Gemini may ask which one you meant.

For a video, name the series or title and say Downloads. Airshift searches that folder for matches and sends the matching relative names and temporary IDs to the model so it can choose the episode. The tool skips reparse points, limits search depth to five levels and returns up to 100 matches. It rechecks the file before launching VLC from Program Files. An audio preference depends on the available tracks and their metadata. It does not verify the spoken language. Ordinary session screenshots can still show local file information.

## How Airshift checks each step

The model receives playback evidence across views. Airshift distinguishes audio and subtitle selections using group labels, column headings and checked states. A hidden menu does not erase the last observation for the same player. If a player exposes no reliable selection, the assistant should report what it cannot verify. On a verified top-level Chrome page, a blank video background can use the Page clicks rule. An ambiguous target or a changed page can still stop input.

**Activity** shows the requested operation, reasons for review, model decision count and total elapsed time. It also shows when a Live connection is reused. Live timings separate local input, waiting for a fresh frame and screen checks with upload. Model thinking, speech and network delays also affect total elapsed time.

A single decision can focus and fill a verified empty Chrome search or chat field. A search can also press Enter if the same search field still contains the exact text and the page appears unchanged. Chat submission takes a separate decision. Each input goes through the local permission checks. A change in focus, text or page can cut the sequence short.

If the model supplies invalid arguments, Airshift reports the error and asks for another decision before any input occurs. Cancellation, denied permissions and possibly completed writes remain separate from this recovery path.

Both modes track unsuccessful attempts. After two misses a specialized helper becomes unavailable for the current stage. Airshift asks Gemini to use visible controls or a different route. This does not guarantee it will find the target. After a click, scroll or keystroke Airshift checks a fresh screen. It can wait for a page to settle, point again when a target moved before the click, or stop if repeated attempts make no progress. An unchanged screen can also mean a delayed submission. Airshift treats an issued click differently from one it skipped before sending input.

In Chrome, Windows accessibility data helps distinguish links in repeated lists. Airshift groups similar links, includes their order and nearby numbers, and lets the model select an item. A request such as “Show me the third article” scrolls the result into view and points at it. “Open it” requests a click. Airshift checks the title and destination under the pointer again after approval. You can also ask it to scroll and compare counts or ratings. Check what it counted, especially on pages with sponsored results, short clips or mixed lists.

Some pages expose only part of their content to Windows. Airshift samples up to 65 distinct HTTPS links from the first 180 accessible link elements. It can also use ordinary screen coordinates. Counts and grouping are estimates, and a comparison only covers observed results.

Airshift looks for the scrolling panel that contains a selected link. If Windows cannot identify a panel it tries the link's column. For a specific item or number, Gemini can use `find_text` to bring an accessible label into view without clicking it. The model then reads the displayed value. A page that loads content only while scrolling may take several steps. Progress permits more scrolling. An expired reference triggers a fresh inspection and another selection. Airshift never reuses the position of an expired link as a substitute.

Submitting a command collapses Activity and returns focus to the target window. Switching applications still stops pending input. To keep a temporary menu visible after pointing, Airshift can move the pointer a pixel and back about every 0.65 seconds for up to 36 seconds. Moving the pointer yourself or changing windows interrupts the refresh. Automatic caption clicks require a recognized control that still matches the target at dispatch. Unfamiliar controls may need approval.

While a text model is deciding, Airshift samples the same foreground window locally about every 0.85 seconds. It checks for changes before acting and sends the next observation on the next step. **Activity** shows the model's proposed action and view, pointer coordinates, successful dispatch labels where available, automatic permissions and skipped actions. A proposal is not proof that the click ran. Activity also separates observation time from model latency and shows provider failures. A successful decision resets the consecutive text failure budget.

Opening a search panel can focus a field that carries only a placeholder. Airshift checks the empty field that appeared on the same site and remembers its identity for the next input. A live query may add the exact text to the page URL without invalidating search submission. The rule still checks the field, value, tab contents and site. This exception does not apply to chat messages.

The model can receive selected, pressed and checked states, the previous click's label and coordinates, and alternate controls after a blocked repeat. After two rejected repeat clicks, a text decision must reconsider the next action before completing. Three repeated proposals can still stop the task. No alternative is clicked automatically by the repeat guard. Airshift can also use a separate browser or editor launch action when the desktop or taskbar has focus.

See [test notes](QA.md) and [sanitized model traces](tests/session-traces.json) for actual examples. These are static test artifacts. Normal sessions do not write these traces to disk.

When typing another generated message in a recognized chat field, Airshift can require an exact excerpt from the visible reply. It checks that excerpt again after approval. This helps catch invented replies, but cannot prove who wrote the text or that the model interpreted it correctly. Review both the recipient and the proposed message before allowing it. Some custom editors do not expose their field or reply to Windows.

## Drafts and editors

Line breaks and tabs are supported in a file draft. Airshift normalizes Windows line endings. Keyboard typing remains single-line to prevent unexpected submissions. If a model tries to type multiple lines directly, Airshift asks it to propose a draft instead.

Try “Create hello.py in VS Code with a Hello World example. Do not run it.” Review the proposed filename, content and editor. A one-time approval lets Airshift create a new UTF-8 file under `%USERPROFILE%\Documents\Airshift Drafts`. Only plain filenames in supported text and source formats are accepted. Airshift checks the saved bytes and can open the file in VS Code or Notepad. The file tool never overwrites files or runs their contents. Saving and opening are separate outcomes. If the editor fails to open, check the folder before retrying.

## Models and screen sharing

Typed tasks use `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite` as fallback. Each step sends a fresh image with the request and recent actions. Voice tasks use `gemini-4-live` with `gemini-live-1` as fallback. The microphone uses local voice activity detection. Spoken audio goes directly to the Live API, and Gemini's returned input transcript supports follow-ups. Only a pending clarification can reuse a Live connection, for at most two further turns with a 25-second idle timeout. The microphone and screen are not streamed between requests. Changing modes, clearing context or stopping discards the connection. During a request, Airshift shares a frame roughly every second and requests a fresh frame immediately after a tool result. Airshift suspends screenshot streaming for permission review and stops it when the task ends.

Use a screen with demo content. Screenshots include the primary monitor, including other visible windows and notifications. Airshift masks its own panels. Text steps can include both the previous and current screenshots. During Chrome inspections and scrolling, Gemini can also receive matching text labels, link labels, list positions and nearby numbers, including from offscreen items. The app holds recent conversation and audio in memory. A fallback can receive the current request, including buffered speech, recent steps and a fresh screenshot. If Live disconnects after an action, Airshift can switch to the text model using the finished transcript, recent actions and a fresh view. Without a transcript it stops. It does not replay that audio after a committed action. The next model can also be subject to project quota. See [Gemini API terms](https://aistudio.google.com/docs/terms) and [rate limits](https://aistudio.google.com/docs/rate-limits).

Gemini can also receive visible Chrome and desktop control labels, roles, positions and focus information. Control discovery runs alongside initial screen capture and can return a partial list on slow pages. When the model tries to finish after the first screen, Airshift may check once for related offscreen headings and share matches. After text entry or a label lookup, Gemini can receive short excerpts of visible page text. This includes personal content on a signed-in page. Close sensitive tabs and keep credentials off screen.

Tasks pause for clarification or end after a model result, an error, 36 action attempts or four minutes. Up to eight fresh attempts can recover a moved or missing target. Repeated actions, old frames and lack of progress have separate limits. One speech segment lasts up to 45 seconds. Changing the focused window can stop an action. The model interprets screenshots and may misidentify a target or outcome.

## Run the offline demo

1. Click **Notepad demo** in setup to open the original single-document assistant. The offline workflow uses a blank tab and saves a verified UTF-8 copy in the project's `demo` folder.
2. Open a blank Notepad tab and select its window in Airshift. Use **Refresh** if the window is missing.
3. Leave **Offline demo** selected and click **Run demo**. Airshift switches to Notepad, enters the list, verifies it, and saves `demo/packing.txt`. Repeat runs pick a new filename.
4. Open the result using **Open demo folder**. Hold **F8** briefly or click **Stop** to stop before the next group of keystrokes. If you switch away from Notepad during a run, Airshift stops at the next focus check.

## Custom commands in the Notepad demo

Select **Gemini** and enter your API key. The key field is editable in either mode and shows how many characters you've entered. Use **Show** to check the value. It hides again when you leave the Airshift window. The key stays in the current session. You can also supply it through the `GEMINI_API_KEY` environment variable. The default model is `gemini-3.5-flash-lite`.

Try “Write a short checklist for a weekend bike ride and save it as ride.txt.” Use demo content. Gemini receives the command and returns the document and filename. Existing files are preserved.

## Local preview in the Notepad demo

Select the Notepad window and click **Screenshot** to open a local preview. Keep the full window visible on the primary monitor. PyAutoGUI captures the selected screen region, so overlapping windows can show up. The button works in both modes and keeps the image on your computer.
