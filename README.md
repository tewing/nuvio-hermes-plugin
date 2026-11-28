# nuvio-hermes-plugin

A [Hermes Agent](https://hermes-agent.nousresearch.com) plugin that lets an agent manage a [Nuvio](https://nuvio.tv) account: profiles, libraries and addons.

It uses the official [Nuvio Server API](https://nuvio.tv/docs/server-api), and works with a self-hosted Nuvio backend too. It is pure Python standard library, with no dependencies.

## Tools

Always available (read-only):

| Tool                      | What it does                                                      |
| ------------------------- | ----------------------------------------------------------------- |
| `nuvio_status`            | Signed-in account, whether writes are enabled, per-profile counts |
| `nuvio_list_profiles`     | Profiles 1-6 with name, avatar and addon sharing                  |
| `nuvio_get_library`       | A profile's library, with optional title search and type filter   |
| `nuvio_list_addons`       | A profile's addons in display order                               |
| `nuvio_get_watch_history` | A profile's recently watched titles                               |
| `nuvio_list_avatars`      | Avatar IDs for profiles                                           |

Only registered when `NUVIO_ALLOW_WRITES=true`:

| Tool                         | What it does                                                 | Confirmation |
| ---------------------------- | ------------------------------------------------------------ | ------------ |
| `nuvio_add_library_items`    | Add titles to a library; titles already there are left alone | no           |
| `nuvio_remove_library_items` | Remove titles from a library                                 | yes          |
| `nuvio_create_profile`       | Create a profile in the first free slot                      | no           |
| `nuvio_update_profile`       | Rename, change avatar or addon sharing                       | no           |
| `nuvio_delete_profile`       | Delete a profile and all of its data (never profile 1)       | yes          |
| `nuvio_add_addon`            | Install an addon by manifest URL                             | no           |
| `nuvio_remove_addon`         | Uninstall an addon                                           | yes          |

## Safety

- **Read-only by default.** Write tools are not registered unless `NUVIO_ALLOW_WRITES` is `true`, `1` or `yes`.
- **Two-step confirmation.** A destructive tool's first call changes nothing. It returns a preview and a `confirm_token`. The change only happens when the tool is called again with the same arguments and that token within 5 minutes. Tokens are single use and tied to the exact arguments.
- **Profile 1 is protected.** It is Nuvio's primary profile and cannot be deleted.
- **Backups before every write.** The data being changed is saved as JSON under `$NUVIO_STATE_DIR/backups/` first. Restoring is a manual job on purpose.
- **Full-replace endpoints are handled for you.** Nuvio's profile and addon endpoints replace the whole list, so the plugin always reads the current list, changes it, and sends it back complete. Library changes use the item-level endpoints, never the legacy full replace.

## Configuration

| Variable                        | Default                                   | Purpose                                                            |
| ------------------------------- | ----------------------------------------- | ------------------------------------------------------------------ |
| `NUVIO_API_KEY`                 | none (required)                           | Nuvio's public publishable key, printed in the [Server API docs](https://nuvio.tv/docs/server-api) |
| `NUVIO_EMAIL`, `NUVIO_PASSWORD` | none                                      | Account sign-in                                                    |
| `NUVIO_REFRESH_TOKEN`           | none                                      | Alternative to email and password, used for the first sign-in only |
| `NUVIO_ALLOW_WRITES`            | off                                       | Register the write tools                                           |
| `NUVIO_STATE_DIR`               | `$HERMES_HOME/nuvio` or `~/.hermes/nuvio` | Rotated refresh token (mode 0600) and backups                      |
| `NUVIO_API_URL`                 | `https://api.nuvio.tv`                    | Point at a self-hosted backend                                     |
| `NUVIO_CLIENT_ID`               | `nuvio-hermes-plugin`                     | Origin ID attached to library sync events                          |

`NUVIO_API_KEY` is the same public key every Nuvio client uses. It identifies the app, not your account, and is not a secret. For a self-hosted backend, use that backend's key.

Nuvio has no OAuth, so the plugin needs either the account password or a refresh token. Refresh tokens rotate on every use. The plugin saves the newest one in `NUVIO_STATE_DIR`, so keep that directory on persistent storage. If it is lost, the plugin falls back to `NUVIO_EMAIL` and `NUVIO_PASSWORD`.

Supply credentials through your secret manager of choice as environment variables. Never commit them. Under a multiplexed Hermes gateway the plugin reads them from the active profile's secrets (its `.env` or `secrets:` source), not the process env, so only the profiles you give them to can use the account.

## Install

```bash
hermes plugins install tewing/nuvio-hermes-plugin --enable
```

Set the environment variables above, restart Hermes, then ask the agent to run `nuvio_status`.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests run offline against a fake Nuvio backend.

## License

MIT
