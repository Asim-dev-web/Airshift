# Airshift

Airshift is a Windows desktop assistant for writing short documents into a blank Notepad tab. It verifies the editor contents and saves a UTF-8 copy in the project's `demo` folder. The open Notepad tab stays editable after the copy is saved.

## Run the offline demo

1. Double-click **Launch Airshift.cmd**. The launcher opens the Windows WPF panel and installs Python dependencies into a project-local environment on first run if needed.
2. Open a blank Notepad tab and select its window in Airshift. Use **Refresh** if the window is missing.
3. Leave **Offline demo** selected and click **Run demo**. Airshift switches to Notepad, enters the list, verifies it, and saves `demo/packing.txt`. Repeat runs pick a new filename.
4. Open the result using **Open demo folder**. Hold **F8** briefly or click **Stop** to stop before the next group of keystrokes. If you switch away from Notepad during a run, Airshift stops at the next focus check.

## Try a custom command

Select **Gemini** and enter your API key. The key field is editable in either mode and shows how many characters you've entered. Use **Show** to check the value. It hides again when you leave the Airshift window. The key stays in the current session. You can also supply it through the `GEMINI_API_KEY` environment variable. The default model is `gemini-3.5-flash-lite`.

Try “Write a short checklist for a weekend bike ride and save it as ride.txt.” Use demo content. Gemini receives the command and returns the document and filename. Existing files are preserved.

## Screenshots

Select the Notepad window and click **Screenshot** to open a local preview. Keep the full window visible on the primary monitor. PyAutoGUI captures the selected screen region, so overlapping windows can show up. The button works in both modes and keeps the image on your computer.
