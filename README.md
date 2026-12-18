# Finest for Home Assistant

The Finest Home app for iPhone, iPad and Android needs this integration: the app talks to your Home Assistant through it.

The app: [app.finest.rs](https://app.finest.rs). Documentation: [docs.finest.rs](https://docs.finest.rs).

## Requirements

- Home Assistant 2026.11 or newer
- An administrator account in Home Assistant

The full list is in the documentation, under [Requirements](https://docs.finest.rs/get-started/requirements).

## Install

The Finest Home app can install it for you. To install it yourself, use Home Assistant's Marketplace (HACS, built in since 2026.11):

1. In Home Assistant, open **Settings** > **Marketplace**.
2. Select **Add from link** at the top right. The first time, agree to the Marketplace's warning and connect your GitHub account when it asks.
3. Enter `https://github.com/finest-home/integration`, choose the type **Integration**, and add it.
4. Open **Finest** and install it.
5. Restart Home Assistant.
6. Open **Settings** > **Devices & services** > **Add integration**, search for **Finest** and choose the owner of the home.

**Finest** now appears in the Home Assistant sidebar for administrators. To connect your phone, follow [the documentation](https://docs.finest.rs).

On Home Assistant OS you can use the [Finest add-on](https://github.com/finest-home/addons) instead. Use one or the other, not both.

## Updates

When the Marketplace shows an update for Finest, install it and restart Home Assistant.

## Who can do what

Everyone you invite gets their own Home Assistant user. Finest decides what the app shows each person and which Finest actions they may take (skipping the alarm, the family calendar, changing settings), and enforces those on the server. Opening a doorbell's door is not a separate permission: it works for someone when the doorbell or its lock is among their devices.

Someone you limit to chosen devices (kinds of device, rooms or single devices) gets a Home Assistant group of their own ("Finest: Jelena"), so Home Assistant itself holds them to it: they can see the rest of the home but not control it, from the app, from other software or by voice, and the logbook shows their name for what they do. Rooms count the devices placed in them. If Home Assistant doesn't accept that group, Finest makes them read-only instead and the People tab says so. New residents start with Everything, guests limited. Two exceptions: a Home Assistant administrator keeps their rights, so only the app limits them; and Home Assistant does not check actions that name no device, such as sending a notification or running a `shell_command`. People with Everything, owners and co-owners are regular users who can control every device.

## Problems and ideas

Report them in [finest-home/support](https://github.com/finest-home/support/issues). Issues there are public: never post tokens, passwords, sign-in links, invite links, QR codes or unredacted logs.

Account, billing and privacy questions, and security problems, go to [support@finest.rs](mailto:support@finest.rs).

## About this repository

This repository holds the published releases of Finest for Home Assistant: each commit is one release, exactly as it ships. Contributions are welcome: open a pull request against the latest release. We apply accepted changes in Finest's own repository with your name on them, they appear here in the next release, and your pull request is then closed with a link to that release. Details are in [CONTRIBUTING.md](CONTRIBUTING.md).

The source of the Finest Home app is public too, under the same licence: [finest-home/app](https://github.com/finest-home/app).

## License

[PolyForm Shield License 1.0.0](LICENSE). You may read this code, install it, change it and share it for any purpose except providing a product that competes with Finest. That makes it source-available. Installing it on your own Home Assistant, or on a customer's for use with the Finest Home app, is not competing.

Third-party notices are in [NOTICE](NOTICE).
