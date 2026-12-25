# Security

## Reporting a problem

Please don't open a public issue. Write to the address on the [maintainer's GitHub profile](https://github.com/inboxpraveen). Say which version you use and how to reproduce the problem. You will get an answer within a few days.

| Version | Gets fixes |
|---|---|
| 3.x | yes |
| 2.x and older | no, please upgrade |

## What AudioFP does

- It doesn't start on a network address without a key. Keys are compared in constant time. A second key can only search and read.
- Without a key it only serves its own computer. It refuses foreign host names, and changes that come from other websites.
- The server only indexes folders in `AUDIOFP_INDEX_ROOTS` when it runs in production, and symbolic links can't lead out of them. Only recordings that are in the library can be played. Only files in the upload folder can be deleted.
- Uploaded files get new names. Their size is limited, and uploads stop when the disk is nearly full.
- ffmpeg may only read the formats AudioFP supports, which leaves out playlists that point to other files. It has no network access and a time limit.
- Pages carry a content security policy that allows nothing from other servers.
- Unexpected errors tell the caller nothing but a request id, which leads to the details in the log.
- Links to recordings carry a token for one track that expires after an hour, not the key.

## What it leaves to you

- HTTPS. Put a reverse proxy in front, see [Deployment](docs/DEPLOYMENT.md#https-with-nginx).
- User accounts, limits per user and a record of who did what.
- Encryption of the database and the recordings on disk.
- Updates of ffmpeg and libsndfile, which read whatever people upload. If those people are strangers, use the Docker image. It runs without privileges and with a read-only file system.
