//! Manual, stable-channel updates. Neither the local HTTP control API nor the
//! model can select a download URL, signing key or destination.
use anyhow::{bail, ensure, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use ring::{digest, signature};
use serde::Deserialize;
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{Cursor, Read, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use tempfile::TempDir;

const VERSION: &str = env!("CARGO_PKG_VERSION");
const REPO: &str = "josephsteuerjr/praxis-relay";
const KEY: &str = "UKnzWbyUmobt+3oXBAd3K1MNQqq2qf4605cASHeLtAs=";
const MAX_ARCHIVE: usize = 200 * 1024 * 1024;
const MAX_MANIFEST: usize = 64 * 1024;
const HEADLESS: &str = if cfg!(windows) {
    "praxis-relay-headless.exe"
} else {
    "praxis-relay-headless"
};
const DESKTOP: &str = "praxis-relay-desktop.exe";
const DOCS: &[&str] = &[
    "AGENT-GUIDE.md",
    "ПАМЯТКА.md",
    "README.md",
    "LICENSE",
    "LICENSE-APACHE",
    "NOTICE",
    "PLATFORMS.md",
    "BUILD-PASSPORT.json",
];

#[derive(Deserialize)]
struct Release {
    tag_name: String,
    draft: bool,
    prerelease: bool,
}
#[derive(Deserialize)]
struct Manifest {
    repository: String,
    version: String,
    assets: BTreeMap<String, Asset>,
}
#[derive(Deserialize)]
struct Asset {
    bytes: usize,
    sha256: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Format {
    Windows,
    Tar,
    Dmg,
    Deb,
    Rpm,
}
#[derive(Debug)]
struct Target {
    os_arch: &'static str,
    format: Format,
}

impl Target {
    fn portable(&self) -> bool {
        matches!(self.format, Format::Windows | Format::Tar)
    }
    fn name(&self, version: &str) -> String {
        let arch = self.os_arch;
        match self.format {
            Format::Windows => format!("praxis-relay-{version}-windows-x64.zip"),
            Format::Tar => format!("praxis-relay-{version}-{arch}-headless.tar.gz"),
            Format::Dmg => format!("praxis-relay-{version}-{arch}.dmg"),
            Format::Deb => format!("praxis-relay_{version}_amd64.deb"),
            Format::Rpm => format!("praxis-relay-{version}-1.x86_64.rpm"),
        }
    }
}

fn root() -> Result<PathBuf> {
    Ok(std::env::current_exe()?
        .canonicalize()?
        .parent()
        .context("Missing program directory")?
        .to_owned())
}
fn detect(exe: &Path) -> Result<Target> {
    let path = exe.parent().context("Missing program directory")?;
    let (os_arch, format) = match (std::env::consts::OS, std::env::consts::ARCH) {
        ("windows", "x86_64") => ("windows-x64", Format::Windows),
        ("linux", "x86_64") => {
            let format = if path == Path::new("/usr/bin") || path == Path::new("/bin") {
                let owner = |tool: &str, flag: &str| {
                    Command::new(tool)
                        .arg(flag)
                        .arg(exe)
                        .output()
                        .is_ok_and(|r| {
                            r.status.success()
                                && String::from_utf8_lossy(&r.stdout).starts_with("praxis-relay")
                        })
                };
                if owner("/usr/bin/dpkg-query", "-S") {
                    Format::Deb
                } else if owner("/usr/bin/rpm", "-qf") {
                    Format::Rpm
                } else {
                    bail!("Пакет реле не найден. Проверьте менеджер пакетов системы.")
                }
            } else {
                ensure!(
                    exe.file_name().is_some_and(|s| s == HEADLESS)
                        && !path.join("praxis-relay-desktop").exists(),
                    "Установите обновление средствами дистрибутива Linux"
                );
                Format::Tar
            };
            ("linux-x64", format)
        }
        ("macos", arch @ ("aarch64" | "x86_64")) => {
            let mut magic = [0u8; 4];
            File::open(exe)?.read_exact(&mut magic)?;
            let universal = matches!(
                u32::from_be_bytes(magic),
                0xcafebabe | 0xcafebabf | 0xbebafeca | 0xbfbafeca
            );
            let name = if universal {
                "macos-universal"
            } else if arch == "aarch64" {
                "macos-arm64"
            } else {
                "macos-x86_64"
            };
            let app = path.ends_with("Contents/MacOS");
            ensure!(
                app || exe.file_name().is_some_and(|s| s == HEADLESS),
                "Требуется пакет macOS"
            );
            (name, if app { Format::Dmg } else { Format::Tar })
        }
        _ => bail!("Нет сборки для этой платформы"),
    };
    Ok(Target { os_arch, format })
}

fn version(s: &str) -> Result<[u32; 3]> {
    let mut result = [0; 3];
    let mut numbers = s.split('.');
    for n in &mut result {
        let part = numbers.next().context("Invalid stable version")?;
        *n = part.parse()?;
        ensure!(part == n.to_string(), "Invalid stable version");
    }
    ensure!(numbers.next().is_none(), "Expected a stable version");
    Ok(result)
}
fn verify(manifest: &[u8], sig: &[u8], expected: &str, name: &str) -> Result<Asset> {
    signature::UnparsedPublicKey::new(&signature::ED25519, STANDARD.decode(KEY)?)
        .verify(manifest, sig)
        .map_err(|_| anyhow::anyhow!("Ошибка подписи манифеста обновления"))?;
    let mut doc: Manifest = serde_json::from_slice(manifest)?;
    ensure!(
        doc.repository == REPO && doc.version == expected && version(expected)? > version(VERSION)?,
        "Неверная версия или источник обновления"
    );
    let asset = doc
        .assets
        .remove(name)
        .context("В манифесте нет пакета для этой платформы")?;
    ensure!(
        (1..=MAX_ARCHIVE).contains(&asset.bytes),
        "Недопустимый размер обновления"
    );
    Ok(asset)
}

fn check_bytes(asset: &Asset, data: &[u8]) -> Result<()> {
    ensure!(
        data.len() == asset.bytes,
        "Загрузка прервалась. Размер файла не совпадает"
    );
    let hash = digest::digest(&digest::SHA256, data);
    let hex: String = hash.as_ref().iter().map(|b| format!("{b:02x}")).collect();
    ensure!(asset.sha256 == hex, "Ошибка SHA-256. Файл повреждён");
    Ok(())
}

fn trusted(url: &url::Url) -> bool {
    url.scheme() == "https"
        && url.port_or_known_default() == Some(443)
        && matches!(
            url.host_str(),
            Some(
                "github.com"
                    | "api.github.com"
                    | "objects.githubusercontent.com"
                    | "release-assets.githubusercontent.com"
            )
        )
}
async fn get(
    client: &reqwest::Client,
    url: String,
    limit: usize,
    progress: Option<&(dyn Fn(String) + Sync)>,
) -> Result<Vec<u8>> {
    ensure!(trusted(&url::Url::parse(&url)?), "Unexpected update origin");
    let mut response = client.get(url).send().await?.error_for_status()?;
    ensure!(
        response.content_length().is_none_or(|n| n <= limit as u64),
        "Слишком большой файл"
    );
    let mut out = Vec::new();
    let mut last = 0;
    while let Some(bytes) = response.chunk().await? {
        ensure!(
            bytes.len() <= limit - out.len(),
            "Загрузка превысила разрешённый размер"
        );
        out.extend_from_slice(&bytes);
        let pct = out.len() * 100 / limit;
        if pct > last {
            if let Some(report) = progress {
                report(format!("Загрузка {pct}%"));
            }
            last = pct;
        }
    }
    Ok(out)
}

fn lock_file(dir: &Path, name: &str) -> Result<File> {
    let path = dir.join(name);
    plain_or_absent(&path)?;
    Ok(File::options()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(path)?)
}
fn exclusive(dir: &Path, name: &str) -> Result<File> {
    let file = lock_file(dir, name)?;
    file.try_lock()
        .context("Реле занято. Завершите текущую работу или дождитесь обновления")?;
    Ok(file)
}
const RUN: &str = ".praxis-relay-running.lock";
const UPDATE: &str = ".praxis-relay-update.lock";

/// Protect a portable installation even across different RELAY_AUTH_DIRs.
/// Never require a writable program directory just to run installed packages.
pub(crate) fn running_lease() -> Result<Option<File>> {
    let exe = std::env::current_exe()?.canonicalize()?;
    if !detect(&exe).is_ok_and(|t| t.portable()) {
        return Ok(None);
    }
    let dir = root()?;
    let file = match lock_file(&dir, RUN) {
        Ok(f) => f,
        Err(_) if !dir.join(RUN).exists() => return Ok(None),
        Err(e) => File::open(dir.join(RUN)).map_err(|_| e)?,
    };
    file.try_lock_shared()
        .context("Выполняется обновление реле")?;
    Ok(Some(file))
}

pub struct Prepared {
    _lock: File,
    target: Target,
    data: Vec<u8>,
    manifest: Vec<u8>,
    signature: Vec<u8>,
    pub version: String,
}
pub enum State {
    Info(String),
    Available(String, String, bool),
    Ready(Prepared),
}

pub async fn fetch(install: Option<&str>, progress: &(dyn Fn(String) + Sync)) -> Result<State> {
    let client = reqwest::Client::builder()
        .user_agent(concat!("Praxis-Relay/", env!("CARGO_PKG_VERSION")))
        .redirect(reqwest::redirect::Policy::custom(|attempt| {
            if attempt.previous().len() < 5 && trusted(attempt.url()) {
                attempt.follow()
            } else {
                attempt.error("Unexpected release redirect")
            }
        }))
        .connect_timeout(Duration::from_secs(12))
        .timeout(Duration::from_secs(180))
        .build()?;
    progress("Проверяю стабильную версию на GitHub…".into());
    let latest: Release = serde_json::from_slice(
        &get(
            &client,
            format!("https://api.github.com/repos/{REPO}/releases/latest"),
            1024 * 1024,
            None,
        )
        .await?,
    )?;
    ensure!(
        !latest.draft && !latest.prerelease,
        "Требуется стабильный выпуск"
    );
    let v = latest
        .tag_name
        .strip_prefix('v')
        .context("Неверный тег GitHub")?;
    if version(v)? <= version(VERSION)? {
        return Ok(State::Info(format!(
            "Установлена {VERSION}. Новее стабильных версий нет."
        )));
    }
    let target = detect(&std::env::current_exe()?.canonicalize()?)?;
    let name = target.name(v);
    let url = |file: &str| format!("https://github.com/{REPO}/releases/download/v{v}/{file}");
    let manifest = get(&client, url("UPDATE.json"), MAX_MANIFEST, None).await?;
    let signature = get(&client, url("UPDATE.json.sig"), 64, None).await?;
    let asset = verify(&manifest, &signature, v, &name)?;
    let Some(want) = install else {
        return Ok(State::Available(
            v.into(),
            format!("{VERSION} → {v} · {name}"),
            target.portable(),
        ));
    };
    ensure!(
        want.is_empty() || want == v,
        "Вышла другая версия. Проверьте обновления заново"
    );
    let dir = if target.portable() {
        root()?
    } else {
        dirs::cache_dir()
            .context("Нет папки кэша")?
            .join("praxis-relay")
    };
    fs::create_dir_all(&dir)?;
    let lock = exclusive(&dir, UPDATE)?;
    progress(format!("{VERSION} → {v} · {name}"));
    let data = get(&client, url(&name), asset.bytes, Some(progress)).await?;
    progress("Проверяю SHA-256…".into());
    check_bytes(&asset, &data)?;
    Ok(State::Ready(Prepared {
        _lock: lock,
        target,
        data,
        manifest,
        signature,
        version: v.to_owned(),
    }))
}

fn plain_or_absent(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(meta) => {
            ensure!(
                meta.is_file() && !meta.is_symlink(),
                "Небезопасный путь {}",
                path.display()
            );
            #[cfg(windows)]
            {
                use std::os::windows::fs::MetadataExt;
                ensure!(
                    meta.file_attributes() & 0x400 == 0,
                    "Обнаружена точка повторной обработки"
                );
            }
            Ok(true)
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

fn expected(target: &Target) -> Vec<&'static str> {
    let mut names = DOCS.to_vec();
    names.push(HEADLESS);
    if target.format == Format::Windows {
        names.push(DESKTOP);
    }
    names
}

fn extract(dir: &Path, target: &Target, v: &str, data: &[u8]) -> Result<TempDir> {
    let stage = tempfile::Builder::new()
        .prefix(".relay-stage-")
        .tempdir_in(dir)?;
    let mut names = expected(target);
    let mut left = MAX_ARCHIVE * 2;
    let mut write = |name: &str, input: &mut dyn Read| -> Result<()> {
        let at = names
            .iter()
            .position(|&s| s == name)
            .context("Неизвестный путь или повтор файла в архиве")?;
        names.remove(at);
        let mut f = File::create_new(stage.path().join(name))?;
        let n = std::io::copy(&mut input.take(left as u64 + 1), &mut f)? as usize;
        ensure!(n > 0 && n <= left, "Размер распакованных файлов недопустим");
        left -= n;
        #[cfg(unix)]
        if name == HEADLESS {
            use std::os::unix::fs::PermissionsExt;
            f.set_permissions(fs::Permissions::from_mode(0o755))?;
        }
        f.sync_all()?;
        Ok(())
    };
    if target.format == Format::Windows {
        let mut z = zip::ZipArchive::new(Cursor::new(data))?;
        ensure!(z.len() == DOCS.len() + 2, "Неверное число файлов ZIP");
        for i in 0..z.len() {
            let mut f = z.by_index(i)?;
            ensure!(f.is_file() && !f.is_symlink(), "Недопустимый тип файла ZIP");
            let name = f.name().to_owned();
            write(&name, &mut f)?;
        }
    } else {
        let prefix = format!("praxis-relay-{v}-{}-headless", target.os_arch);
        let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(data));
        for file in tar.entries()? {
            let mut f = file?;
            let path = String::from_utf8(f.path_bytes().to_vec())?;
            if f.header().entry_type().is_dir() && path.trim_end_matches('/') == prefix {
                continue;
            }
            ensure!(
                f.header().entry_type().is_file(),
                "Недопустимый тип файла TAR"
            );
            let name = path
                .strip_prefix(&format!("{prefix}/"))
                .context("Неверный путь в TAR")?;
            write(name, &mut f)?;
        }
    }
    ensure!(names.is_empty(), "Отсутствуют файлы программы");
    let passport: serde_json::Value =
        serde_json::from_slice(&fs::read(stage.path().join("BUILD-PASSPORT.json"))?)?;
    let platform = if target.format == Format::Windows {
        "x86_64-pc-windows-msvc"
    } else {
        target.os_arch
    };
    ensure!(
        passport["version"] == v && passport["target"] == platform,
        "Архив другой платформы или версии"
    );
    Ok(stage)
}

fn launch(program: &Path) -> Command {
    let mut cmd = Command::new(program);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    cmd
}
fn probe(program: &Path, v: &str) -> Result<()> {
    let mut child = launch(program)
        .arg("--update-probe")
        .arg(v)
        .spawn()
        .context("Не удалось запустить новую программу")?;
    let start = Instant::now();
    loop {
        if let Some(status) = child.try_wait()? {
            ensure!(status.success(), "Проверка запуска {v} не прошла");
            return Ok(());
        }
        if start.elapsed() > Duration::from_secs(30) {
            let _ = child.kill();
            let _ = child.wait();
            bail!("Нет ответа при пробном запуске")
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

fn swap(
    dir: &Path,
    stage: &Path,
    names: &[&str],
    test: impl FnOnce() -> Result<()>,
) -> Result<PathBuf> {
    // Preflight the complete set before moving any file. Keep the backup on
    // the same volume. NTFS permits renaming a running image, never truncate it.
    for name in names {
        plain_or_absent(&dir.join(name))?;
    }
    let backup = tempfile::Builder::new()
        .prefix(".relay-previous-")
        .tempdir_in(dir)?
        .keep();
    let mut moved = Vec::new();
    let operation = (|| -> Result<()> {
        for name in names {
            let dest = dir.join(name);
            if plain_or_absent(&dest)? {
                fs::rename(&dest, backup.join(name))?;
            }
            moved.push(*name);
            fs::rename(stage.join(name), dest)?;
        }
        test()
    })();
    if let Err(failure) = operation {
        let mut errors = Vec::new();
        for name in moved.into_iter().rev() {
            let dest = dir.join(name);
            let restore = (|| -> Result<()> {
                if plain_or_absent(&dest)? {
                    fs::rename(&dest, stage.join(name))?;
                }
                if backup.join(name).exists() {
                    fs::rename(backup.join(name), &dest)?;
                }
                Ok(())
            })();
            if let Err(err) = restore {
                errors.push(format!("{name}: {err}"));
            }
        }
        ensure!(
            errors.is_empty(),
            "{failure:#}. Резервная папка {}. Ошибки отката: {errors:?}",
            backup.display()
        );
        let _ = fs::remove_dir(&backup);
        bail!("{failure:#}. Возвращена прежняя версия");
    }
    Ok(backup)
}

impl Prepared {
    pub fn native(&self) -> bool {
        !self.target.portable()
    }

    pub fn package(self, open: bool) -> Result<String> {
        ensure!(self.native(), "Expected a managed package");
        let dir = dirs::download_dir()
            .or_else(dirs::home_dir)
            .context("Нет папки загрузок")?;
        fs::create_dir_all(&dir)?;
        let folder = tempfile::Builder::new()
            .prefix("Praxis-Relay-")
            .tempdir_in(dir)?;
        let path = folder.path().join(self.target.name(&self.version));
        let mut file = File::create_new(&path)?;
        file.write_all(&self.data)?;
        file.sync_all()?;
        drop(file);
        let _ = folder.keep();
        let method = match self.target.format {
            Format::Dmg => "Закройте реле и перенесите приложение из DMG в Applications.",
            Format::Deb => "Закройте реле и установите DEB через менеджер пакетов (apt install).",
            Format::Rpm => "Закройте реле и установите RPM через менеджер пакетов (dnf install).",
            _ => unreachable!(),
        };
        if open {
            let tool = if cfg!(target_os = "macos") {
                "/usr/bin/open"
            } else {
                "/usr/bin/xdg-open"
            };
            let _ = Command::new(tool).arg(&path).spawn();
        }
        Ok(format!(
            "Проверено и сохранено в {}. {method}",
            path.display()
        ))
    }

    fn install(self, desktop: Option<bool>) -> Result<String> {
        let dir = root()?;
        let running = exclusive(&dir, RUN)?;
        let passport = dir.join("BUILD-PASSPORT.json");
        if plain_or_absent(&passport)? {
            let old: serde_json::Value = serde_json::from_slice(&fs::read(passport)?)?;
            let old_version = old["version"].as_str().context("Нет версии в паспорте")?;
            ensure!(
                version(old_version)? <= version(VERSION)?,
                "Файлы уже обновлены. Перезапустите реле"
            );
        }
        let stage = extract(&dir, &self.target, &self.version, &self.data)?;
        let names = expected(&self.target);
        let mut lease = Some(running);
        let v = &self.version;
        let backup = swap(&dir, stage.path(), &names, || {
            probe(&dir.join(HEADLESS), v)?;
            if self.target.format == Format::Windows {
                probe(&dir.join(DESKTOP), v)?;
            }
            if let Some(start) = desktop {
                drop(lease.take());
                restart(&dir, start, v)?;
            }
            Ok(())
        })?;
        Ok(format!(
            "Установлена версия {v}. Прежние файлы в {}",
            backup.display()
        ))
    }

    /// The helper inherits the profile and receives only signed bytes over
    /// stdin. It rechecks everything independently after the UI exits.
    pub fn handoff(self, start: bool) -> Result<()> {
        ensure!(
            self.target.format == Format::Windows,
            "Expected Windows portable ZIP"
        );
        let helper = root()?.join(HEADLESS);
        ensure!(
            plain_or_absent(&helper)?,
            "Для обновления распакуйте оба EXE из Windows ZIP"
        );
        probe(&helper, VERSION).context("Установите оба EXE одной версии из Windows ZIP")?;
        let mut child = launch(&helper)
            .args([
                "--apply-desktop",
                &self.version,
                if start { "start" } else { "idle" },
            ])
            .stdin(Stdio::piped())
            .spawn()?;
        let mut pipe = child.stdin.take().context("Нет канала установки")?;
        pipe.write_all(&(self.manifest.len() as u32).to_le_bytes())?;
        pipe.write_all(&self.manifest)?;
        pipe.write_all(&self.signature)?;
        pipe.write_all(&self.data)?;
        Ok(())
    }
}

fn desktop_cmd(dir: &Path, start: bool) -> Command {
    let mut cmd = launch(&dir.join(DESKTOP));
    cmd.arg(if start { "--start-api" } else { "--idle-api" });
    cmd
}

fn restart(dir: &Path, start: bool, v: &str) -> Result<()> {
    let token = uuid::Uuid::new_v4().to_string();
    let marker = dir.join(format!(".relay-ready-{token}"));
    let mut child = desktop_cmd(dir, start)
        .env("RELAY_UPDATE_READY", &token)
        .env("RELAY_UPDATE_RESULT", format!("Установлена версия {v}."))
        .spawn()?;
    let begin = Instant::now();
    loop {
        if let Some(status) = child.try_wait()? {
            bail!("Окно завершилось при запуске ({status})");
        }
        if fs::read_to_string(&marker).is_ok_and(|s| s == v) {
            let _ = fs::remove_file(marker);
            return Ok(());
        }
        if begin.elapsed() > Duration::from_secs(45) {
            child.kill()?;
            child.wait()?;
            bail!("Окно не подтвердило запуск");
        }
        std::thread::sleep(Duration::from_millis(150));
    }
}

/// Called by the UI after the first successful IPC render.
pub fn desktop_ready() -> Result<()> {
    if let Ok(value) = std::env::var("RELAY_UPDATE_READY") {
        let token = uuid::Uuid::parse_str(&value)?;
        File::create_new(root()?.join(format!(".relay-ready-{token}")))?
            .write_all(VERSION.as_bytes())?;
    }
    Ok(())
}

pub(crate) fn apply_desktop(v: &str, start: bool) -> Result<()> {
    let dir = root()?;
    let target = detect(&std::env::current_exe()?.canonicalize()?)?;
    ensure!(
        target.format == Format::Windows,
        "Unsupported desktop update"
    );
    let mut pipe = std::io::stdin().lock();
    let mut size = [0; 4];
    pipe.read_exact(&mut size)?;
    let len = u32::from_le_bytes(size) as usize;
    ensure!(len <= MAX_MANIFEST, "Manifest too large");
    let mut manifest = vec![0; len];
    pipe.read_exact(&mut manifest)?;
    let mut signature = vec![0; 64];
    pipe.read_exact(&mut signature)?;
    let asset = verify(&manifest, &signature, v, &target.name(v))?;
    let mut data = Vec::new();
    pipe.take((asset.bytes + 1) as u64).read_to_end(&mut data)?;
    check_bytes(&asset, &data)?;
    let wait = Instant::now();
    let lock = loop {
        if let Ok(lock) = exclusive(&dir, UPDATE) {
            break lock;
        }
        ensure!(
            wait.elapsed() < Duration::from_secs(60),
            "Другая установка занята"
        );
        std::thread::sleep(Duration::from_millis(100));
    };
    // Parent shutdown drops its running lease and releases WebView/single-instance.
    std::thread::sleep(Duration::from_millis(800));
    let prepared = Prepared {
        _lock: lock,
        target,
        data,
        manifest,
        signature,
        version: v.to_owned(),
    };
    if let Err(err) = prepared.install(Some(start)) {
        desktop_cmd(&dir, start)
            .env(
                "RELAY_UPDATE_RESULT",
                format!("Обновление не установлено. {err:#}"),
            )
            .spawn()?;
        return Err(err);
    }
    Ok(())
}

pub(crate) async fn cli(install: bool) -> Result<()> {
    let state = fetch(install.then_some(""), &|s| eprintln!("{s}")).await?;
    let result = match state {
        State::Info(s) | State::Available(_, s, _) => s,
        State::Ready(p) if p.native() => p.package(false)?,
        State::Ready(p) => p.install(None)?,
    };
    println!("{result}");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stable_platform_and_origin() {
        for s in [
            "1.0",
            "1.2.0-beta",
            "01.2.3",
            "1.3.0/../file",
            "1.3.0+build",
            "1.3.0.1",
        ] {
            assert!(version(s).is_err());
        }
        for u in [
            "http://github.com/x",
            "https://github.com.evil.example/a",
            "https://github.com:9090",
        ] {
            assert!(!trusted(&url::Url::parse(u).unwrap()));
        }
        for (arch, fmt, expected) in [
            ("windows-x64", Format::Windows, "windows-x64.zip"),
            ("linux-x64", Format::Tar, "linux-x64-headless.tar.gz"),
            ("linux-x64", Format::Deb, "_amd64.deb"),
            ("linux-x64", Format::Rpm, "-1.x86_64.rpm"),
            ("macos-x86_64", Format::Dmg, "macos-x86_64.dmg"),
            ("macos-arm64", Format::Tar, "macos-arm64-headless.tar.gz"),
            ("macos-universal", Format::Dmg, "macos-universal.dmg"),
        ] {
            assert!(Target {
                os_arch: arch,
                format: fmt
            }
            .name("1.4.0")
            .ends_with(expected));
        }
        assert!(verify(b"{}", &[0; 64], "999.0.0", "fake").is_err());
    }
    #[test]
    fn rollback_restores_exact_set() {
        let root = tempfile::tempdir().unwrap();
        let dir = root.path();
        let stage = tempfile::tempdir_in(dir).unwrap();
        for s in ["a", "b", "local_auth", "mine"] {
            fs::write(dir.join(s), s).unwrap();
        }
        for s in ["a", "b", "new"] {
            fs::write(stage.path().join(s), "updated").unwrap();
        }
        let result = swap(dir, stage.path(), &["a", "b", "new"], || {
            bail!("probe failed")
        });
        assert!(result.unwrap_err().to_string().contains("probe failed"));
        for s in ["a", "b", "local_auth", "mine"] {
            assert_eq!(fs::read_to_string(dir.join(s)).unwrap(), s);
        }
        assert!(!dir.join("new").exists());
        let lease = exclusive(dir, UPDATE).unwrap();
        assert!(exclusive(dir, UPDATE).is_err());
        drop(lease);
        assert!(exclusive(dir, UPDATE).is_ok());
    }
    #[test]
    fn tar_cannot_replace_user_files() {
        let temp = tempfile::tempdir().unwrap();
        let data = Vec::new();
        let mut tar = tar::Builder::new(flate2::write::GzEncoder::new(data, Default::default()));
        let mut header = tar::Header::new_gnu();
        header.set_size(1);
        header.set_cksum();
        tar.append_data(
            &mut header,
            "praxis-relay-1.4.0-linux-x64-headless/local_auth/key",
            "x".as_bytes(),
        )
        .unwrap();
        let data = tar.into_inner().unwrap().finish().unwrap();
        let target = Target {
            os_arch: "linux-x64",
            format: Format::Tar,
        };
        assert!(extract(temp.path(), &target, "1.4.0", &data).is_err());
        assert!(!temp.path().join("local_auth").exists());
    }
}
