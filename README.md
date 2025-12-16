# Download IEEE Papers

Download a bunch of papers from IEEE Xplore!

## Usage

Put URLs into a text file, such as `paperlist.txt`, separated by newlines.
The accepted format is:
```
https://ieeexplore.ieee.org/document/000
https://ieeexplore.ieee.org/document/001
...
```

Run the script using the following command:
```bash
> python ieee_downloader.py --input=paperlist.txt --out=papers --workers=8
```

## Disclaimer

This script was originally built for personal use.
Only download PDFs for Open Access papers or when you have proper authorization through your session/subscription.
This tool is not intended to or capable of bypassing paywalls.
