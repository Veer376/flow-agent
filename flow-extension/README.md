# Flow Agent for Flow Takes

This unpacked Chrome extension connects the local Flow Agent runtime to Google Flow and Flow Music. Your coding agent calls the API on your computer. This panel checks the connection and lets you disconnect the profile.

1. Use the [Flow Takes setup guide](https://github.com/Veer376/flow-takes/blob/main/skills/flow-takes/references/setup.md) to install the matching runtime.
2. In a dedicated Chrome profile, load the folder printed by setup through **Developer mode → Load unpacked** in `chrome://extensions`.
3. Sign in to the account you want to use, open the selected Flow project and start the local server.
4. Open the side panel and check the session. Ask your agent to check the balance before creating media.

Only keep one profile connected. Chrome must remain open during a job. Stop the server and disable the extension to fully disconnect. A submitted job can still complete or consume credits.

The connector uses the Chrome scripting API on Flow and Flow Music, storage for connection state and pending responses, alarms for reconnection, and the side panel. The connector only connects to loopback. It verifies the paired server before reporting session readiness or accepting work. Keep the private pairing.json file in the installed extension folder out of backups you share. Use only with accounts, projects and services that authorize this integration. See [the runtime notes](../README.md).
