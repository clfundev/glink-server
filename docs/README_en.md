<h1 align="center">Glink</h1>

<p align="center"><strong>Remotely control a Windows PC using Android devices on the same LAN</strong></p>

<p align="center">
  Languages:
  <a href="../README.md">简体中文</a> |
  <a href="./docs/README_en.md">English</a>
</p>



## Requirements

+ Python 3.11+
+ Windows
+ The PC and the Android phone must be on the same LAN / Wi-Fi



## How to Run

```sh
# 1. Create a virtual environment
python -m venv .venv

# 2. Activate the virtual environment
.venv\Scripts\activate

# 3. Upgrade pip (optional)
python -m pip install --upgrade pip

# 4. Install the build tool
pip install build

# 5. Build
python -m build

# 6. Install
pip install -e .

# 7. Run
glink-server
```



## Connect Your Phone

1. Make sure the Android phone and the Windows PC are connected to the same Wi-Fi.
2. Install and run the [Glink client](https://gitee.com/clfundev/glink-android) on your phone.
3. The client will automatically discover servers on the LAN and list it on the home page. Tap to connect and view/control the PC.



## Security Notice

> [!CAUTION]
>
> Currently, communication between the client and the server is unencrypted (plaintext). DO NOT use it on untrusted networks!



## Streaming parameters

Streaming parameters can be changed with environment variables; no code changes are needed:

| Variable | Default | Description |
| --- | --- | --- |
| `GLINK_FPS` | `20` | Target frame rate (1–60) |
| `GLINK_JPEG_QUALITY` | `80` | JPEG quality (1–100); higher means sharper frames and more bandwidth |

```sh
# Example: 30 fps with JPEG quality 70
set GLINK_FPS=30
set GLINK_JPEG_QUALITY=70
glink-server
```



## Debugging (VS Code)

1. Install the Python extension in VS Code (already listed in `.vscode\extensions.json`)

2. Create launch.json in the `.vscode` directory:

   ```json
   {
       "version": "0.2.0",
       "configurations": [
           {
               "name": "glink-server",
               "type": "debugpy",
               "request": "launch",
               "module": "glink_server.main",
               "cwd": "${workspaceFolder}",
               "python": "${workspaceFolder}/.venv/Scripts/python.exe",
               "console": "externalTerminal",
               "justMyCode": false,
               "env": {
                   "PYTHONUNBUFFERED": "1",
                   "PYTHONPATH": "${workspaceFolder}/src",
                   "GLINK_FPS": "20",
                   "GLINK_JPEG_QUALITY": "70"
               }
           }
       ]
   }
   ```

3. Press F5 to run the project, and then you can set breakpoints and debug
