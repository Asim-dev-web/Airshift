# Airshift

Airshift is a Windows desktop assistant. The WPF bar controls a Python session that sends the current screen and your typed or spoken request to Gemini, performs one action at a time and checks subsequent screenshots.

## Start a session

1. Double-click **Launch Airshift.cmd** on a 64-bit Windows PC with Python 3.11 or newer, the Windows .NET Framework 4.x compiler and Chrome. The launcher sets up a private Python environment and builds the WPF application. Close an existing Airshift session before relaunching.
2. Enter a Gemini API key or set `GEMINI_API_KEY` before launch. **Show** reveals the key until the setup window loses focus. The key and model edits last for this session. Start opens the floating bar. The first model request checks the key with Google.
3. Drag the Airshift symbol to keep the bar clear of the target. Use the primary monitor. Bring the desired app to the foreground before entering a command.
4. In **Text**, try “Open Chrome and search for the James Webb telescope.” Follow up with “Click the first result.” In **Voice**, speak after the listening indicator appears. Headphones help prevent speaker feedback. Choose **Text** to turn off microphone input.
5. Inspect the target, text or URL when prompted. **Allow once** permits a single action. **Decline and stop** cancels it. An approval expires after 60 seconds. Airshift can scroll a Chrome document and point at a result without a prompt. Opening a page link, clicking an unknown control, typing, pressing Enter and scrolling outside Chrome require review.
6. Press **F8** or click **Stop** to drop a task, silence output and turn off the microphone. Already completed actions remain in effect. A new instruction interrupts the current request and carries recent context into the next one. **Activity → Clear context** starts fresh. The gear ends the session and returns to setup.

## Chrome and Incognito

Try “Open Chrome in Incognito and go to YouTube.” Airshift can open the site directly in a new private window and check Chrome’s Incognito badge and address. Incognito is a Chrome browsing mode. The active screen, including private windows, is still shared with Gemini while a task runs.

Airshift can move the pointer, maximize a window, open blank Chrome tabs, and focus the address bar or open the menu when Windows identifies the native Chrome control. It can open an explicitly named YouTube, Google, GitHub or Wikipedia homepage without a prompt.

With Chrome active, try “Maximize the window and then search for notyourtype.” Airshift verifies the window size and searches in the same tab, including in Incognito. Google and YouTube have search shortcuts. You can name either provider explicitly. A search from a blank tab defaults to Google. On other sites, Airshift looks for the site's own search field.

## How Airshift checks each step

Airshift sends one action at a time. After a click, scroll or keystroke it checks a fresh screen. It can wait for a page to settle, point again when a target moved before the click, or stop if repeated attempts make no progress. An unchanged screen can also mean a delayed submission. Airshift treats an issued click differently from one it skipped before sending input.

In Chrome, Windows accessibility data helps distinguish links in repeated lists. Airshift groups similar links, includes their order and nearby numbers, and lets the model select an item. A request such as “Show me the third article” scrolls the result into view and points at it. “Open it” requests a click. Airshift checks the title and destination under the pointer again after approval. You can also ask it to scroll and compare counts or ratings. Check what it counted, especially on pages with sponsored results, short clips or mixed lists.

Some pages expose only part of their content to Windows. Airshift samples up to 65 distinct HTTPS links from the first 180 accessible link elements. It can also use ordinary screen coordinates. Counts and grouping are estimates, and a comparison only covers observed results.

## Models and screen sharing

Typed tasks use `gemini-3.5-flash-lite` with `gemini-3.1-flash-lite` as fallback. Each step sends a fresh image with the request and recent actions. Voice tasks use `gemini-4-live` with `gemini-live-1` as fallback. The microphone uses local voice activity detection. Spoken audio goes directly to the Live API, and Gemini's returned input transcript supports follow-ups. Each voice turn opens a Live connection and shares frames at up to one per second. Airshift suspends screenshot streaming for permission review and stops it when the task ends.

Use a screen with demo content. Screenshots include the primary monitor, including other visible windows and notifications. Airshift masks its own panels. Text steps can include both the previous and current screenshots. During Chrome inspections and scrolling, Gemini can also receive link labels, list positions and nearby numbers, including from offscreen items. The app holds recent conversation and audio in memory. A fallback can receive the current request, including buffered speech, recent steps and a fresh screenshot. The next model can also be subject to project quota. See [Gemini API terms](https://aistudio.google.com/docs/terms) and [rate limits](https://aistudio.google.com/docs/rate-limits).

Tasks pause for clarification or end after a model result, an error, 24 actions or four minutes. One speech segment lasts up to 45 seconds. Changing the focused window can stop an action. The model interprets screenshots and may misidentify a target or outcome.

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
