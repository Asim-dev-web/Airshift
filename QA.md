# Airshift navigation and voice test notes

## Starting from the floating bar

The compiled WPF bar submitted a request with Chrome closed, the text field focused and no previous window available. Airshift created a launch-only view and opened regular Chrome. A first run reached the site and stopped when the model asked to type without a focused editor. The revised engine requested a click on the relevant field and did not send the attempted keystrokes.

On the second run, Flash Lite 3.5 opened Chrome and Kaggle. Flash Lite 3.1 took over, recovered from an unfocused typing attempt, clicked Search, entered the query and reported the number from the results view. The run took about 50 seconds with no approval prompts or manual focusing. The results view and a separate detail-page check produced different numbers. The app does not force an extra page visit to reconcile counts.

The resting bar is 486 by 66 WPF layout units. Long responses stay available through the status tooltip and Activity.

## Playback completion, focus and permissions

The earlier Activity excerpts identify proposed actions, reviews and skipped clicks. They lack the original screenshots, focus handles, typed search value and model responses for the wrong-language run. The following observations come from new tests.

| Test | Observation |
| --- | --- |
| Signed-in streaming player | Local Windows automation resumed the requested film. The player exposed Pause, two Hindi buttons and separate checkmark images. A hover expanded the parent name, causing a redundant menu click to be skipped. Initial markers showed English audio and English closed captions. After one Hindi audio click and one Off click, reopening the menu verified both choices. No reviews. |
| Gemini completion | A generated player with independent controls produced one audio click, one subtitle click and done with Flash Lite 3.5. On a separate synthetic rendering of the final verified state, Flash Lite 3.5 and 3.1 both returned done as the next action. |
| Signed-in dataset site | Local input checked search, typing, Enter, a matching dataset link and finding the Downloads label on the requested dataset. No reviews. The test checked label visibility, not a particular number. |
| Signed-in Claude | The empty composer exposed a multiline ProseMirror field. Its verified domain and typing rule passed. No personal messages were sent. |
| Offline practice conversation with real models | Text and Live each sent the first message, waited for a reply, and confirmed the correct day and time without reviews on successful runs. Early Live attempts guessed while the reply was pending, omitted supporting text, or produced unrelated tool fields. An unsupported reply was blocked. A later run triggered two reviews because “Confirmed” matched a control keyword. The final Live run used evidence, sent the correct follow-up and returned audio. |
| Focus and Notepad | The compiled WPF bar returned focus to an isolated Chrome window after submit. A failed early Notepad focus check withheld input. Two subsequent blank-tab tests wrote a sample, verified exact text and cleared only the sample, with no review. |
| Local videos | Flash Lite 3.5 selected the sixth episode from eight invented filenames and requested English. The VLC test verified the episode title of a silent generated clip. Its title contains an extra space. No personal files were searched and no real audio track was verified. |

The signed-in tests used locally selected actions through the Airshift engine. The model tests used generated screens and recorded synthetic speech. No private account screenshot was used in those model tests.

### What the model sees

These are shortened observations from the tests. Labels, coordinates and selection evidence are data. They do not authorize actions.

~~~text
Before     Pause visible, English checked in Audio, English [CC] checked in Captions
           Hindi at (796,416) in Audio, Hindi at (919,370) in Captions
After 1    playback_observed=true, audio_confirmed=true, captions_off_confirmed=false
After 2    playback_observed=true, audio_confirmed=true, captions_off_confirmed=true
Replay     gemini-3.5-flash-lite  done
Replay     gemini-3.1-flash-lite  done
~~~

The generic guard rejects a conflicting language, keeps attempted choices separate from checked choices, and carries evidence across hidden menus within a task and player title. It does not prove audio by listening. Changed layouts, inaccessible custom controls, localized labels, and multiple requested languages can reduce coverage.

### Live timings

On one synthetic spoken player run, speech ended at 3.37 s, the first action arrived at 3.53 s and done arrived at 11.81 s. The run finished at 14.81 s. The previous 16.44 s sample included an extra typing action, so these numbers do not establish a fixed speedup. In the successful voice chat run the first action came at 8.93 s from the start of audio playback and done at 19.83 s. Local actions and the fresh frame are only part of that time. The new log separates them from the model delay. Network latency, response generation and the final spoken reply still vary.

The dashboard defaults to Trusted chat for Gemini and Claude. Changing that preset changes both text and Live behavior. Reviews can still occur for unknown origins, changed drafts, unverified fields, sensitive content and saving files. A detected deletion cannot inherit Page clicks.

## Search, playback and voice recovery, December 31

The [model traces](tests/session-traces.json) contain sanitized test observations, structured model actions, skipped requests and independently checked outcomes. They exclude screenshots, audio, credentials and personal browser data. The Activity log supplied by the user shows outcomes but does not contain the original model payloads. These traces come from new runs. The input coordinates use 0 to 1000 on each axis.

### What happened on real Hotstar

The public, signed-out Chrome tests used an isolated profile. The allowed actions were opening search, entering the title, submitting the search and reading results. The test stopped before opening a movie or subscribing.

1. The collapsed sidebar exposed a **Search** tab with an unnamed button inside it. Hovering changed that button's label to **Search** while its Windows runtime ID stayed the same. Before the fix, one attempt failed the pixel check and another failed the control comparison. A subsequent attempt asked for approval because the search button was treated as a submission. Airshift now uses the parent tab's label for an unnamed button and distinguishes opening the search interface from submitting text.
2. The field label was **Movies, shows and more**. It contained no search keyword. The control could appear after the opening animation finished. In an intermediate test the new field missed the first check and the test stopped at the typing prompt. The final version checks again on the next view, within four seconds, and binds the empty focused field on that origin. It checks identity again before typing.
3. The page added the typed query to the URL as results arrived. The old submission receipt required an identical URL. The new search rule accepts an added query parameter carrying the exact typed value, with the same host, path, previous parameters, fragment, window and field. Chat and unrelated submissions have separate rules.

| Run | Decisions and outcome | Prompts |
| --- | --- | --- |
| Flash Lite 3.5, submit | Click Search, type, Enter, done. Verified the title and subscription message in the accessible result. About 15 seconds from model selection to verification. | 0 |
| Flash Lite 3.5, live results | Click Search, type, request a wait, done. Airshift saw the page update and refreshed the observation. The only inputs were click and type. About 17 seconds. | 0 |
| Gemini 4 Live | Synthetic speech, click Search on view 7, type on view 12, Enter on view 14, done on view 22. The visible result confirmed Avengers Endgame: Encore and Subscribe to Watch. About 15.5 seconds from the end of speech to the written result. Returned 299,522 bytes of audio. | 0 |

The signed-out result required a subscription. Actual Hindi playback on Hotstar remains unverified. Playback checks below use an isolated, generated Chrome page with a selection control and a separate launch button. Its test adapter supplies a simulated HTTPS origin. The real Hotstar runs used the production origin checks.

### Why the same option was requested repeatedly

The older context said that a click had been attempted at a coordinate. The repeat guard blocked another input, then asked the model to locate the target again. It did not reliably convey the control's state or what else could be tried. The updated observation includes the last control label and point, any reported selection state, and nearby alternatives. Rejected duplicate requests no longer instruct the model to find the same target.

In **two_injected_duplicates** the real 3.1 Flash Lite model chose Hindi at (321, 553). The test injected the same request twice to recreate the supplied loop. Airshift blocked both. View 4 reported Hindi as pressed, listed Watch Now at (289, 701) and recorded two rejected proposals. Gemini selected Watch Now, then reported completion on view 5. The page independently reported one language change and playback in Hindi. An earlier experiment had excluded all clicks from the recovery step. That caused a false completion on the details screen. The final recovery allows a different click and defers completion until the model checks again.

Flash Lite 3.5 also passed the already-selected case with zero additional language changes. The full Live test used synthetic speech, search, a recent result, language selection and Watch Now. Both runs ended in the expected player state without prompts. These are individual tests. A custom video player may not expose its state to Windows.

### Voice and service interruptions

The desktop, taskbar and terminal error came from the local input guard. The original log cannot identify which surface was active. The old controller ended the whole task when a proposed direct action hit that guard. In the fault test, the first action was deliberately changed to a desktop click. The new controller sent no click and returned a list of available actions. Gemini Live requested Chrome and then verified completion. Three additional synthetic starting surfaces passed with simulated launches. In a separate test a synthetic desktop and voice command launched a real isolated Chrome process, verified by its foreground window and process ID. No terminal input was sent.

The Live tests used generated 16 kHz speech through the voice detector and counted response audio without playing it. They do not measure this user's microphone recognition. The text engine now counts consecutive provider failures. A successful intervening decision restores the retry budget, so a later HTTP 503 can still switch models. A continuous outage can still stop the task. The 99 offline tests include injected intermittent outages, changes in field identity, selection state, duplicate proposals and blocked inputs. Eleven separate integration checks covered cancellation, automatic fallback, denied or expired permissions and streaming.

## Earlier test rounds

## Recovery and voice checks, December 30

The tests used Windows, isolated Chrome and VS Code profiles, synthetic English commands and controlled pages. Model calls used the configured Gemini service with test content. The original Kaggle dataset, YouTube Shorts page and JioHotstar video were not reproduced. The earlier signed-in Kaggle navigation check below covered a different task. These results describe individual runs.

| Issue | Diagnosis, change and evidence |
| --- | --- |
| Long pages | Every scroll incurred another decision and an expensive scan. Earlier limits also counted scrolling that made progress. On an 88-item test page the local scroll and inspection took about 1.27 seconds before optimization and 0.55 seconds in an intermediate benchmark. Direct label lookup took about 0.40 seconds. Later matching also reads short related headings. The final 3.1 Flash Lite run scrolled, revealed Downloads and reported **12,483**, confirmed in visible Chrome text. An earlier run had mistaken read counts for downloads. |
| Response time | A successful caption run spent 0.1–0.3 seconds observing and 2.5–3.2 seconds waiting for the model per step. The 3.1 count test included a roughly seven-second model response. Activity records both times. Airshift samples the screen locally while a text decision is pending. Shorter timeouts can trigger a fallback sooner and consume another request. |
| Expired links | Chrome inspections can replace the reference set. A revealed target now keeps its reference. Lost references cause a new inspection. An ambiguous title never selects a link by its old position. 3.1 Flash Lite opened Your Work in the independent sidebar test after one scroll. |
| Multiline source | Sending lines through the keyboard could issue unintended Enter presses. The draft tool accepts tabs and normalizes line breaks. The model gets a correction if it chooses multiline typing. Gemini created a five-row triangle loop in a temporary **triangle.py**, then the fallback verified the real VS Code title without duplicating the file. Synthetic speech also produced a saved draft in a separate test with the editor launch simulated. The generated Python was parsed and inspected without running it. |
| Expanded bar | WPF could retain focus when a task began. A compiled bar test expanded Activity, gave the bar focus, submitted a command with the worker disconnected, and verified that the tray collapsed and the same isolated Chrome window regained focus. A separate regression checks that the recovery path leaves other applications alone. |
| Disappearing controls | The test player hid controls after 1.2 seconds and changed the video background every 250 ms. A deliberate three-second delay, 3.5 Flash Lite text and Gemini 4 Live speech each passed in Chrome. The player title independently verified captions off. The local file fixture simulated an HTTPS origin for control classification. Automatic clicks require a matching accessible control. A player drawn on a canvas can still need manual input. |
| Voice detection | The earlier detector triggered in six of seven synthetic noise cases. The revised gate triggered in none of those seven, and all 15 clean, noisy and attenuated speech samples gave exactly one start and end. These are segmentation checks, not transcription scores. Short local physical microphone probes received 16 kHz audio and still detected possible speech in the room. The probes collected aggregate levels without saving or uploading microphone audio. A real speaker's recognition accuracy and audible playback remain unverified. |
| Lost voice tasks | A new detection could cancel an active request. Auto now pauses during work, playback and a short echo tail. Another failure was a Live turn ending after a pointer move. A post-action observation, continuation reminder and bounded reconnect before possible side effects helped the caption task finish. A lost connection after a click, typing or file operation stops the task to avoid replay. For reliable control over start and end, use **Shift + click Voice → Record → Finish**. |

The offline suite passed 75 tests. Eleven additional integration checks covered fallback, permissions, interruptions, stop commands, context reset and streaming with simulated services. Live read a test word from an image and returned audio. Speech tests counted output bytes without playing them. F8 is the immediate stop control while Auto is busy. In a shared room, Manual mode avoids activating on other speakers.

One Manual voice run missed the value on a simulated image-only page. An initial Chrome run asked for help after seeing only the read counts on the first screen. Airshift now checks once for matching offscreen headings if the first response tries to finish or ask immediately. A regression test exercises that recovery without clicking. In the two final Chrome runs, Gemini 4 Live recognized the synthetic command, chose a direct lookup, read **12,483** and returned spoken audio both times. Each took about 15 seconds through the final decision, including the recorded command. A changing page, unsupported accessibility tree or model error can still prevent a correct answer.

## Auto-permission checks

The WPF dashboard was built and rendered offscreen. Tests exercise the shared engine with simulated controls, including the typed message and Enter sequence, one-use text verification, host spoofing, changed targets, blocked operations and unknown actions. A read-only check on signed-out Gemini and Google pages verified that the live fields qualified for focus and typing under the relevant settings. It did not type or submit a message. The earlier navigation tests below predate the permission dashboard.

## What was tested

These are individual Windows runs with real Gemini requests unless marked as simulated. Passing a run does not establish a success rate. The live tests exercised the Python engine with constrained test approvals. They did not exercise every WPF dialog or record a microphone. Speech tests used synthetic English audio in 16 kHz PCM blocks through Airshift’s speech detector and Gemini Live. The test measured returned audio without playing it through speakers.

| Task | Observed outcome |
| --- | --- |
| Signed-in Kaggle | Regular Chrome opened the requested home page. A privacy-filtered test supplied a real link inventory and a redrawn view of public navigation labels. Gemini 3.5 Flash Lite chose to reveal the offscreen Your Work link. After a fresh inspection, 3.1 Flash Lite chose to follow it. Airshift scrolled the relevant panel and clicked once. The URL and title both confirmed [Your Work](https://www.kaggle.com/work). The test supplied the initial inspection, restricted the destination and checked completion locally. It did not stream account screenshots or project names to Gemini. |
| Signed-out site | Initially tried to sign in. After the change it asked for manual sign-in. No credentials were entered. |
| Account dropdown | Both modes opened a profile menu and then My Work on a controlled page with a long feed. Live initially stopped after opening the menu. |
| Independent sidebar | Neither mode was given a link inventory in advance. Text aimed three scrolls at the side panel and followed a link. Voice requested inspection and selected the link. Both reached the verified destination on a local page with a separate, long main feed and a sidebar. |
| Google search | Text and synthetic speech found Tokyo for the capital of Japan. The text run used the backup model. |
| Maps | Both modes reached the Eiffel Tower page in Chrome and finished on retest. Initially the text model proposed an extra click after arrival. The test declined it. In the final text run the model still proposed selecting a suggestion while the title already showed the landmark. Airshift held the click, and the fallback verified the result on view six. The test checked the page title or URL. |
| Private browsing | The text run opened YouTube in a private window. The voice run opened example.org privately. Checked the browser badge and destination. |
| VS Code | Text and voice created a temporary hello.py in separate test directories. Checked saved content and the VS Code window title with extensions disabled. The example was never executed. Earlier runs needed fixes for duplicate creation attempts and editor startup delay. |
| Delayed chat reply | A controlled local page verified a two-message exchange in each mode. The first voice attempt invented a time. On the corrected run the engine rejected missing evidence and the model used the visible reply, Thursday at 4 PM. No messages were sent from the user's Gemini web account. |

## Why the failures happened

- **Window changed** could occur when a title changed within the same window. A new title now normally triggers a fresh view. For keyboard input, Airshift can tolerate animation and title changes when the same Chrome field, page address and contents are verified. A real change of window or display still stops input.
- **The target keeps changing** counted skipped attempts across a task. Airshift now allows up to eight consecutive retries with fresh observations. Progress restores that budget. A changed target discards the old approval. Slower pages can take more time and model requests.
- **Paused a repeated action** could treat a second submission in the same field as a duplicate of the first. A new text entry allows another submission after review. An unchanged repeat is skipped and reported to the model. This can still block an intentional repeat.
- **Scrolling the feed** could never expose an item in a separate navigation panel. The observed link center was at y=1504 in a 1020-pixel-high Chrome window. Airshift now finds the nearest scrollable parent or aims in the target’s column. It checks movement and revalidates the destination and pointer before a click. A revealed link can be used again after verification. Repeated general scrolling is bounded, which can interrupt long searches. Virtual lists may hide items from Windows until they are loaded.
- **Wrong field or extra click** happened when the model confused a browser field with a page search box, when the label disappeared after typing, or when it kept looking for another target after reaching a detail view. The model now sees control roles, labels, focus and centers. A verified previous entry can be shown at submission even when the label disappears. The prompt distinguishes a single displayed result from a list comparison. When an exact submission appears in a changed title, the engine can flag that as evidence. Gemini still has to check the screen. A matching title alone cannot prove success.
- **Invented follow-up** was possible before the reply finished. For generated follow-ups in a recognized repeated field the engine now checks a visible excerpt before and after review. Matching a quotation cannot prove its meaning, author or relevance. A custom editor or a new input field can defeat field matching. Check the intended recipient, message and visible reply before approving.
- **Voice split or stopped early** occurred when a natural pause created two requests or the model ended a turn after an intermediate step. The silence threshold changed from 0.6 to 1.1 seconds, adding about half a second of endpoint delay. Live can receive up to two continuation reminders, which cost time and usage. Parallel action batches are declined.
- **Model availability** varied. HTTP 503 occurred during testing. A backup model can use the current observations and recent steps. The fallback cannot guarantee capacity or preserve identical behavior. HTTP 429 and interrupted connections were also tested with simulated responses.

## Verification and tradeoffs

Run `.venv\Scripts\python.exe -B -m unittest discover -s tests` from this folder to repeat the offline regression suite. The separate development checks also covered expired and declined permissions, a fallback after rate limiting, interruption, standalone spoken and typed stop, memory reset, repeated screenshot delivery, silence and audio buffering.

The model chooses the next action. Windows checks focus, approved actions, link identity, file boundaries and repeat limits. Test fixtures contain task-specific labels and allowed destinations. The installed runtime has no Kaggle route, video-site workflow or Maps query recipe. More observations can improve accuracy but add cost, delay and privacy exposure. On normal runs, screenshots, browser labels and relevant visible text can reach the configured model. The signed-in test used stricter masking than ordinary use.
