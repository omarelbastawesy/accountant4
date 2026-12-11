BUILD THE .EXE WITHOUT INSTALLING ANYTHING (GitHub builds it for you)
=====================================================================
1) Create a NEW private repository on github.com
2) Upload ALL files in this folder to it (keep the .github folder)
   (web: "Add file" -> "Upload files", drag everything, including .github)
3) Open the repo -> Actions tab -> "Build Windows EXE" -> Run workflow
4) After ~3 minutes open the finished run -> Artifacts -> download
   SmartAccounting-Windows -> unzip -> SmartAccounting.exe

Using the exe
- Single file, no Python needed. Put it in any folder / USB and double-click.
- A folder named "instance" (database + backups) is created next to the exe.
  To move or back up your data, copy that folder with the exe.
- Browser opens automatically at http://localhost:5000
- Login: admin / admin123
- If Windows SmartScreen warns (unsigned app): More info -> Run anyway.
