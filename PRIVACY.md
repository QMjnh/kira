# Kira Privacy Policy

*Last updated: 25 December 2026*

Kira is a photo workflow app that runs on your own PC. There is no Kira account and no Kira server. The developer does not receive your photos, your files or your Google data.

## What stays on your PC

- **Your photos and edits**, in the library folder you choose.
- **Kira's working data**: settings, thumbnails, a list of your photos, and a log file of problems. The log leaves out access tokens.
- **Your Google sign-in**, if you connect Google. On Windows it is encrypted for your Windows account. Kira never sees your Google password.

## What Kira does with Google, if you connect it

Google is optional. You connect Google Drive and Google Photos separately, and Kira talks to Google directly from your PC. Google shows the developer totals for all copies of Kira together, such as the number of requests and connected accounts. They do not show who you are or what your files contain.

- **Google Drive** (`drive.file`): Kira creates and updates backup files in a folder named "Kira Library", and reads them again when you restore. It can only reach files that Kira itself created.
- **Google Photos** (`photoslibrary.appendonly`): Kira uploads the finished photos you choose to sync. This permission does not let it see or change photos that are already there.
- **Google Photos website**: if you sign in to Photos web, Kira uses the website with your sign-in. It reads the list and details of your Google Photos library, downloads items you import, adds photos to albums, and archives items when you ask for that or turn it on. The list and thumbnails are kept on your PC.

Kira uses this data only for the features you see in the app. It does not sell it, share it, use it for advertising, or use it to train AI models.

Kira's use and transfer of information received from Google APIs adheres to the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the Limited Use requirements.

## Other connections

- **Your iPad**, if you turn on iPad access: photos travel over your own network between your PC and the iPad you paired.
- **GitHub**: the Windows app asks GitHub whether there is a newer version. Like any website, GitHub sees your IP address. Kira sends nothing about you or your photos.

## Removing your data

- **Disconnect** on Kira's Cloud page signs out of Google and deletes the saved sign-in. **Sign out of Photos web** does the same for the website. You can also remove Kira under [your Google Account's connections](https://myaccount.google.com/connections).
- Files Kira put in your Google Drive or Google Photos are yours. Delete them there if you no longer want them.
- Everything else is on your PC. Delete Kira's data folder to remove it.

## Changes and questions

Changes to this policy appear on this page, and its history is public. For questions, [open an issue](https://github.com/QMjnh/kira/issues). Issues are public, so leave out anything private.
