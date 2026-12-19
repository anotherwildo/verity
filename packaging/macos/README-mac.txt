Verity for macOS

1. Drag Verity to Applications.

2. Install the tools Verity uses, with Homebrew (https://brew.sh):

     brew install flac libcdio-paranoia cdrdao ffmpeg mkvtoolnix libdiscid

   For DVDs and Blu-rays also install MakeMKV from makemkv.com.
   For previews, IINA or VLC (or: brew install mpv).

   Verity checks for these when it starts and tells you what's missing.

3. Open Verity.  If macOS says it can't check the app for malware, right-click
   (or Control-click) Verity in Applications and choose Open, once.

The first time you record a record or tape, macOS asks whether Verity may use the
microphone (that's how macOS names every audio input): allow it.

Guide: https://github.com/anotherwildo/verity#macos
