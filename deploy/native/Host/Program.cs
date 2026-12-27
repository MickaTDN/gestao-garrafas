using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.ServiceProcess;
using System.Text.Json;

namespace GVA;

static class Program
{
    internal static JsonElement Trust = JsonDocument.Parse(ReadTrust()).RootElement;
    internal static string Channel => Trust.GetProperty("channel").GetString()!;
    internal static string Root => Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), Channel == "synthetic" ? "GestaoVertenteAveludada-Teste" : "GestaoVertenteAveludada");
    internal static JsonElement State => JsonDocument.Parse(File.ReadAllText(Path.Combine(Root, "installation.json"))).RootElement;
    internal static string Release => State.GetProperty("release").GetString()!;
    static string ReadTrust() { using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("release-trust.json")!; using var reader = new StreamReader(stream); return reader.ReadToEnd(); }

    [STAThread]
    static int Main(string[] args)
    {
        if (args.Length == 2 && args[0] == "--verify-signer")
        {
            try { Authenticode.Verify(args[1], Trust.GetProperty("authenticode_sha256").GetString()!); return 0; }
            catch { return 1; }
        }
        if (args.Length == 2 && args[0] == "--service")
        { ServiceBase.Run(new NativeService(args[1])); return 0; }
        ApplicationConfiguration.Initialize();
        try
        {
            if (args.Length == 3 && args[0] == "--ci-wizard")
            {
                if (Channel != "synthetic" || Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true") throw new UserError("Apenas validação sintética na CI.");
                var requestData = JsonDocument.Parse(File.ReadAllText(args[2])).RootElement;
                string action = requestData.TryGetProperty("archive", out _) ? "recover" : CanResumeInitial ? "resume-initial" : InstallerAction(args[1]);
                try { return Run(Path.Combine(args[1], "payload"), action, args[1], requestData); }
                finally { File.Delete(args[2]); }
            }
            if (args.Length == 3 && args[0] == "--preflight") { Preflight(args[1], args[2]); return 0; }
            if (args.Length == 3 && args[0] == "--program-target") { SelectProgramTarget(args[1], args[2]); return 0; }
            if (args.Length == 2 && args[0] is "--fresh-stage" or "--quarantine-stage") {
                if (args[0] == "--quarantine-stage" ? Channel != "synthetic" || !CanResumeInitial : Installed || Interrupted) throw new InstallerError(12);
                string stage = Path.Combine(Path.GetDirectoryName(Root)!, "GVA-Stage-" + Guid.NewGuid().ToString("N"));
                SyntheticDemo.RefuseReparse(stage);
                ProgramTarget.Create(stage, administratorsOnly: true);
                File.WriteAllText(Path.Combine(args[1], "stage-path.txt"), stage);
                return 0;
            }
            if (args.Length == 2 && args[0] == "--quarantine-wizard") {
                if (Channel != "synthetic" || !CanResumeInitial) throw new InstallerError(12);
                ValidateFreshStage(args[1]);
                string program = ProgramTarget.Installed(State, Channel);
                ProgramTarget.Validate(program, Root, Channel, existing: true);
                return QuarantineWizard.Show(Path.Combine(args[1], "package"));
            }
            if (args.Length == 2 && args[0] == "--discard-fresh-stage") {
                ValidateFreshStage(args[1]);
                Directory.Delete(args[1], recursive: true);
                return 0;
            }
            if (args.Length >= 3 && args[0] == "--fresh-wizard") {
                string stage = args[1];
                ValidateFreshStage(stage);
                string package = Path.Combine(stage, "package");
                string release = Path.Combine(package, "payload");
                string? published = null;
                string Publish() => published ??= PublishFreshPackage(package, args[2]);
                if (args.Length == 3) return Wizard(package, Publish);
                if (args.Length != 4 || Channel != "synthetic" || Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true") return 1;
                using var requestData = JsonDocument.Parse(File.ReadAllText(args[3]));
                try {
                    string action = requestData.RootElement.TryGetProperty("archive", out _) ? "recover" : "install";
                    if (action == "install") Run(release, "validate-account", package, requestData.RootElement);
                    string destination = Publish();
                    return Run(Path.Combine(destination, "payload"), action, destination, requestData.RootElement);
                } catch (Exception error) { WriteCiFailure(error); return InstallerExitCode(error); }
                finally { File.Delete(args[3]); }
            }
            if (args.Length == 1 && (args[0] == "--backup-wizard" || args[0] == "--recovery-wizard")) {
                bool admin = new System.Security.Principal.WindowsPrincipal(System.Security.Principal.WindowsIdentity.GetCurrent()).IsInRole(System.Security.Principal.WindowsBuiltInRole.Administrator);
                if (!admin) { Process.Start(new ProcessStartInfo(Environment.ProcessPath!, args[0]) { UseShellExecute = true, Verb = "runas" }); return 0; }
                return RecoveryWizard.Show(Release, args[0] == "--recovery-wizard", Directory.GetParent(Release)!.FullName) ? 0 : 1;
            }
            if (args.Length == 1 && args[0] == "--maintenance") { Maintenance(); return 0; }
            if (args.Length == 2 && args[0] == "--wizard") return Wizard(args[1]);
            if (args.Length == 1 && args[0] == "--uninstall") return 1;
            if (args.Length == 2 && args[0] == "--uninstall") {
                string program = ProgramTarget.Installed(State, Channel);
                if (!ProgramTarget.Same(program, Path.GetDirectoryName(Environment.ProcessPath!)!)) throw new InstallerError(15);
                ProgramTarget.Validate(program, Root, Channel, existing: true);
                return Run(Release, "uninstall", cleanupList: args[1]);
            }
            Application.Run(new Dashboard()); return 0;
        }
        catch (Exception error)
        {
            if (args.Length > 0 && args[0] is "--preflight" or "--program-target" or "--uninstall" or "--fresh-stage" or "--quarantine-stage" or "--discard-fresh-stage")
            {
                WriteCiFailure(error);
                return InstallerExitCode(error);
            }
            if (args.Length > 0 && (args[0] == "--ci-wizard" || args[0] == "--fresh-wizard" && args.Length == 4)) {
                WriteCiFailure(error);
                return 1;
            }
            MessageBox.Show("Não foi possível concluir a operação. Preserve os dados e contacte a informática.\n" + (error is UserError ? error.Message : error.GetType().Name), "Gestão Vertente Aveludada", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    static int InstallerExitCode(Exception error) => error switch {
        InstallerError blocked => blocked.Code,
        UnauthorizedAccessException => 14,
        CryptographicException or JsonException or FormatException => 11,
        IOException io when (io.HResult & 0xFFFF) is 39 or 112 => 13,
        _ => 1,
    };

    static void WriteCiFailure(Exception error)
    {
        if (Channel != "synthetic" || Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true" ||
            Environment.GetEnvironmentVariable("RUNNER_TEMP") is not string ci) return;
        try { File.WriteAllText(Path.Combine(ci, "gva-native", "host-error.txt"), error is UserError ? error.Message : error.GetType().Name); }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException) { }
    }

    sealed class InstallerError(int code) : Exception { internal int Code => code; }

    static bool Installed => File.Exists(Path.Combine(Root, "installation.json"));
    static bool Interrupted => File.Exists(Path.Combine(Root, "maintenance.json"));
    static bool CanResumeInitial {
        get {
            if (Channel != "synthetic" || !Installed || !Interrupted || State.GetProperty("version").GetString() != "1.0.0") return false;
            using var document = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(Root, "maintenance.json")));
            var value = document.RootElement;
            return value.TryGetProperty("phase", out var phase) && phase.GetString() == "account-provisioning" &&
                value.TryGetProperty("failed", out var failed) && failed.ValueKind == JsonValueKind.True;
        }
    }
    static bool CanResumeCredentials(string manifest)
    {
        if (!Installed || !Interrupted) return false;
        using var document = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(Root, "maintenance.json")));
        var value = document.RootElement;
        return value.TryGetProperty("phase", out var phase) && phase.GetString() == "credentials-migrating" &&
            value.TryGetProperty("target_sha256", out var hash) &&
            hash.GetString() == Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(manifest))).ToLowerInvariant();
    }
    static bool Repair(JsonElement package, string path) => Installed &&
        State.GetProperty("version").GetString() == package.GetProperty("version").GetString() &&
        State.GetProperty("package_sha256").GetString() == Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(path))).ToLowerInvariant();

    static string InstallerAction(string package) => !Installed ? "install" :
        Repair(JsonDocument.Parse(File.ReadAllBytes(Path.Combine(package, "package.json"))).RootElement, Path.Combine(package, "package.json")) ? "repair" : "update";

    [StructLayout(LayoutKind.Sequential)] sealed class MemoryStatus { public uint length = (uint)Marshal.SizeOf<MemoryStatus>(); public uint load; public ulong totalPhysical, availablePhysical, totalPage, availablePage, totalVirtual, availableVirtual, availableExtended; }
    [DllImport("kernel32.dll", SetLastError = true)] [return: MarshalAs(UnmanagedType.Bool)] static extern bool GlobalMemoryStatusEx([In, Out] MemoryStatus status);
    [DllImport("kernel32.dll", SetLastError = true)] [return: MarshalAs(UnmanagedType.Bool)] static extern bool GetPhysicallyInstalledSystemMemory(out ulong kilobytes);

    static void Preflight(string manifestPath, string installer)
    {
        if (Channel == "synthetic" && (File.Exists(Path.Combine(Root + "-QuarantineControl", "pending.json")) ||
            File.Exists(Path.Combine(Root + "-QuarantineControl", "pending.json.new")))) throw new InstallerError(12);
        bool initialResume = CanResumeInitial;
        var anchor = !initialResume && File.Exists(Path.Combine(Root, "package-policy.json")) ? JsonDocument.Parse(File.ReadAllText(Path.Combine(Root, "package-policy.json"))).RootElement : Trust;
        if (Channel == "release") {
            try { Authenticode.Verify(installer, anchor.GetProperty("authenticode_sha256").GetString()!); }
            catch (UserError) { throw new InstallerError(11); }
        }
        if (File.Exists(Path.Combine(Root + "-RecoveryControl", "pending.json"))) throw new InstallerError(12);
        if (Channel == "release")
        {
            var memory = new MemoryStatus();
            if (!(GetPhysicallyInstalledSystemMemory(out ulong installedKB) ? installedKB >= 16UL * 1024 * 1024 : GlobalMemoryStatusEx(memory) && memory.totalPhysical >= 14UL * 1024 * 1024 * 1024)) throw new InstallerError(16);
            if (new DriveInfo(Path.GetPathRoot(Root)!).AvailableFreeSpace < 8L * 1024 * 1024 * 1024) throw new InstallerError(13);
        }
        byte[] raw = File.ReadAllBytes(manifestPath);
        using var key = ECDsa.Create(); key.ImportFromPem(anchor.GetProperty("public_key").GetString()!);
        byte[] context = System.Text.Encoding.UTF8.GetBytes("gva-windows-package-v1\0");
        byte[] signed = context.Concat(raw).ToArray();
        byte[] sig = Convert.FromBase64String(File.ReadAllText(Path.ChangeExtension(manifestPath, ".sig")));
        if (!key.VerifyData(signed, sig, HashAlgorithmName.SHA256, DSASignatureFormat.Rfc3279DerSequence)) throw new InstallerError(11);
        var next = JsonDocument.Parse(raw).RootElement;
        if (next.GetProperty("channel").GetString() != Channel || next.GetProperty("postgres_major").GetInt32() != 17) throw new InstallerError(11);
        if (initialResume && next.GetProperty("version").GetString() != "1.0.0") throw new InstallerError(12);
        if (Installed)
        {
            var old = Version.Parse(State.GetProperty("version").GetString()!);
            var incoming = Version.Parse(next.GetProperty("version").GetString()!);
            bool uninstalled = State.TryGetProperty("uninstalled", out var removed) && removed.GetBoolean();
            // A recognised uninstall may enter the recovery wizard with compatible,
            // authenticated code. Repair/update still enforce exact/forward-only
            // package validation in Python; this never permits a live downgrade.
            if (Interrupted) {
                if (State.GetProperty("channel").GetString() != Channel || incoming < old) throw new InstallerError(12);
            } else if ((!Repair(next, manifestPath) && (uninstalled || old >= incoming)) || old < Version.Parse(next.GetProperty("minimum_version").GetString()!) || State.GetProperty("channel").GetString() != Channel) throw new InstallerError(11);
        }
        bool removedInstallation = Installed && State.TryGetProperty("uninstalled", out var removedState) && removedState.GetBoolean();
        if (Installed && !Interrupted && !removedInstallation) {
            try {
                string path = Path.Combine(Root, "secrets", "backup-vault.dpapi");
                var file = new FileInfo(path);
                if (file.Length is <= 0 or > 32768 || (file.Attributes & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException();
                byte[] clear = WindowsVault.Transform(File.ReadAllBytes(path), false);
                try {
                    using var vault = JsonDocument.Parse(clear);
                    var value = vault.RootElement;
                    if (value.GetProperty("schema").GetInt32() != 1 ||
                        (value.TryGetProperty("instance", out var instance) && instance.GetString() != State.GetProperty("instance").GetString()) ||
                        !(value.TryGetProperty("password", out var password) && !string.IsNullOrEmpty(password.GetString())) &&
                        !(value.TryGetProperty("pem", out var pem) && !string.IsNullOrEmpty(pem.GetString()) && value.TryGetProperty("phrase", out var phrase) && !string.IsNullOrEmpty(phrase.GetString())))
                        throw new InvalidOperationException();
                } finally { CryptographicOperations.ZeroMemory(clear); }
            } catch { throw new InstallerError(10); }
        }
        else if (Interrupted && !initialResume && !CanResumeCredentials(manifestPath)) throw new InstallerError(12);
        string? fixedPath = Installed ? ProgramTarget.Installed(State, Channel) : ProgramTarget.Pending(Channel);
        var staging = Path.GetDirectoryName(manifestPath)!;
        File.WriteAllText(Path.Combine(staging, "program-path.txt"), fixedPath ?? ProgramTarget.Default(Channel));
        if (fixedPath != null) File.WriteAllText(Path.Combine(staging, "program-fixed.txt"), "1");
        if (!Installed) File.WriteAllText(Path.Combine(staging, "fresh.txt"), "1");
    }

    static string PublishFreshPackage(string package, string program)
    {
        if (Installed || Interrupted) throw new UserError("A instalação mudou durante a preparação. Preserve os ficheiros e volte a abrir o instalador.");
        SelectProgramTarget(Path.Combine(package, "package.json"), program);
        string target = Path.Combine(program, "releases", File.ReadAllText(Path.Combine(package, "release-name.txt")));
        ProgramTarget.Create(target);
        foreach (string directory in Directory.EnumerateDirectories(package, "*", SearchOption.AllDirectories))
            Directory.CreateDirectory(Path.Combine(target, Path.GetRelativePath(package, directory)));
        foreach (string file in Directory.EnumerateFiles(package, "*", SearchOption.AllDirectories)) {
            if (file == Path.Combine(package, "release-name.txt")) continue;
            File.Copy(file, Path.Combine(target, Path.GetRelativePath(package, file)), overwrite: false);
        }
        return target;
    }

    static void ValidateFreshStage(string stage)
    {
        if (!ProgramTarget.Same(Path.GetFullPath(stage), stage) ||
            !ProgramTarget.Same(Path.GetDirectoryName(stage)!, Path.GetDirectoryName(Root)!) ||
            !System.Text.RegularExpressions.Regex.IsMatch(Path.GetFileName(stage), @"\AGVA-Stage-[0-9a-f]{32}\z")) throw new InstallerError(14);
        SyntheticDemo.RefuseReparse(stage);
        ProgramTarget.CheckAcl(new DirectoryInfo(stage));
    }

    internal static string WritePublicTrust(string release)
    {
        string path = Path.Combine(Path.GetDirectoryName(release)!, ".gva-trust-" + Guid.NewGuid().ToString("N") + ".json");
        using var writer = new StreamWriter(new FileStream(path, FileMode.CreateNew, FileAccess.Write));
        writer.Write(Trust.GetRawText());
        return path;
    }

    static void SelectProgramTarget(string manifestPath, string requested)
    {
        var next = JsonDocument.Parse(File.ReadAllBytes(manifestPath)).RootElement;
        string version = next.GetProperty("version").GetString()!;
        if (!System.Text.RegularExpressions.Regex.IsMatch(version, @"\A(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\z")) throw new InstallerError(11);
        string? fixedPath = Installed ? ProgramTarget.Installed(State, Channel) : ProgramTarget.Pending(Channel);
        string program = fixedPath ?? requested;
        if (!ProgramTarget.Same(program, requested)) throw new InstallerError(15);
        bool existing = fixedPath != null && Directory.Exists(program);
        ProgramTarget.Validate(program, Root, Channel, existing);
        long packageBytes = next.GetProperty("files").EnumerateObject().Sum(entry => entry.Value.GetProperty("size").GetInt64());
        if (new DriveInfo(Path.GetPathRoot(program)!).AvailableFreeSpace < packageBytes + 256L * 1024 * 1024) throw new InstallerError(13);
        if (!existing) ProgramTarget.Create(program);
        string releases = Path.Combine(program, "releases");
        if (!Directory.Exists(releases)) ProgramTarget.Create(releases);
        ProgramTarget.Record(Channel, program);
        string selected;
        try { selected = RetryTarget.Select(Root, program, version, Interrupted || Repair(next, manifestPath) || (!Installed && existing)); }
        catch (InvalidOperationException) { throw new InstallerError(15); }
        File.WriteAllText(Path.Combine(Path.GetDirectoryName(manifestPath)!, "release-name.txt"), selected);
    }

    static void Maintenance()
    {
        // Elevation is explicit, limited to maintenance, and uses the Windows UAC prompt.
        bool admin = new System.Security.Principal.WindowsPrincipal(System.Security.Principal.WindowsIdentity.GetCurrent()).IsInRole(System.Security.Principal.WindowsBuiltInRole.Administrator);
        if (!admin) { Process.Start(new ProcessStartInfo(Environment.ProcessPath!, "--maintenance") { UseShellExecute = true, Verb = "runas" }); return; }
        using var form = new Form { Text = "Manutenção — informática", Width = 620, Height = 650 };
        var layout = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, AutoScroll = true, Padding = new Padding(20) }; form.Controls.Add(layout);
        const string maintenanceIntro = "Operações autorizadas de manutenção. Crie e recupere cópias cifradas com conferência antes da substituição.";
        var maintenanceStatus = new Label { Text = WizardOperation.RecoveryAwaitingApproval(Root) ? WizardOperation.RecoveryPendingApproval : maintenanceIntro, Width = 510, Height = 60 };
        layout.Controls.Add(maintenanceStatus);
        bool approvingRecovery = false;
        form.FormClosing += (_, e) => { if (approvingRecovery && e.CloseReason == CloseReason.UserClosing) e.Cancel = true; };
        void RefreshRecoveryStatus() =>
            maintenanceStatus.Text = WizardOperation.RecoveryAwaitingApproval(Root) ? WizardOperation.RecoveryPendingApproval : maintenanceIntro;
        void Button(string label, Action action, bool showCompletion = true) { var b = new Button { Text = label, Width = 450, Height = 45 }; b.Click += async (_, _) => { b.Enabled = false; try { await Task.Run(action); if (showCompletion) MessageBox.Show("Operação concluída."); } catch (Exception e) { MessageBox.Show(e is UserError ? e.Message : "Falha; preserve os dados e contacte a informática."); } finally { b.Enabled = true; } }; layout.Controls.Add(b); }
        Button("Criar cópia de segurança", () => form.Invoke(() => RecoveryWizard.Show(Release, false)));
        Button("Recuperar cópia de segurança", () => form.Invoke(() => {
            RecoveryWizard.Show(Release, true, Directory.GetParent(Release)!.FullName);
            RefreshRecoveryStatus();
        }), showCompletion: false);
        if (Channel == "synthetic") {
            Button("Dados privados da demonstração", () => form.Invoke(() => SyntheticDemoWizard.ShowCredentials(form, Channel, Root)));
            Button("Abrir kit cifrado de demonstração", () => form.Invoke(() => SyntheticDemoWizard.OpenKit(Channel)));
        }
        Button("Preparar publicador HTTPS (configuração aprovada)", () => {
            // File dialog must run on the STA UI thread.
            form.Invoke(() => { using var d = new OpenFileDialog { Filter = "Configuração aprovada|*.json" }; if (d.ShowDialog() == DialogResult.OK) Run(Release, "publisher", input: new { configuration = d.FileName }); });
        });
        Button("Ativar publicador após aprovação de rede", () => {
            form.Invoke(() => { if (MessageBox.Show("A informática confirmou DNS, HTTPS confiável, certificados por dispositivo, CRL e firewall restrita? Não criar encaminhamento de portas na Internet.", "Aprovação de rede", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) == DialogResult.Yes) Run(Release, "enable-publisher", input: new { it_network_ready = true }); });
        });
        Button("Aprovar recuperação após conferência (informática)", () => {
            var request = (RecoveryApprovalRequest?)form.Invoke(() => {
                if (!WizardOperation.RecoveryAwaitingApproval(Root)) {
                    MessageBox.Show(form, "Não há um restauro reconciliado a aguardar aprovação. Se a ativação foi interrompida, preserve os comprovativos e peça à informática que confirme o estado dos serviços.", "Aprovação da recuperação");
                    return null;
                }
                return RecoveryEvidenceDialogs.RequestApproval(form);
            });
            if (request == null) return;
            form.Invoke(() => {
                approvingRecovery = true;
                maintenanceStatus.Text = "A verificar a autorização, a reconciliação e os serviços locais…";
            });
            try {
                Run(Release, "approve-recovery", input: request);
                form.Invoke(() => MessageBox.Show(form, "Aprovação e nova validação concluídas. Os serviços locais da aplicação estão operacionais. O acesso pela rede exige aprovação separada.", "Recuperação aprovada"));
            } finally {
                form.Invoke(() => { approvingRecovery = false; RefreshRecoveryStatus(); });
            }
        }, showCompletion: false);
        Button("Preparar receção de folhas Wi-Fi (informática)", () => form.Invoke(() => {
            using var d = new OpenFileDialog { Filter = "Configuração aprovada|*.json" };
            if (d.ShowDialog() == DialogResult.OK) Run(Release, "configure-sheet-receiver", input: new { configuration = d.FileName });
        }));
        Button("Ativar receção de folhas Wi-Fi", () => form.Invoke(() => {
            if (MessageBox.Show("DNS, certificados individuais, revogação e firewall foram aprovados pela informática?", "Autorizar receção", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) == DialogResult.Yes)
                Run(Release, "control-sheet-receiver", input: new { enable = true, it_network_ready = true });
        }));
        Button("Desativar receção de folhas Wi-Fi", () => Run(Release, "control-sheet-receiver", input: new { enable = false }));
        Button("Preparar Wi-Fi da Gestão (configuração aprovada)", () => form.Invoke(() => {
            using var d = new OpenFileDialog { Filter = "Configuração aprovada|*.json" };
            if (d.ShowDialog() == DialogResult.OK) Run(Release, "configure-management-wifi", input: new { configuration = d.FileName });
        }));
        Button("Ativar Wi-Fi da Gestão", () => form.Invoke(() => {
            if (MessageBox.Show("A informática aprovou DNS, HTTPS, certificados individuais, revogação e firewall restrita?", "Autorizar acesso à Gestão", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) == DialogResult.Yes)
                Run(Release, "control-management-wifi", input: new { enable = true, it_network_ready = true });
        }));
        Button("Desativar Wi-Fi da Gestão", () => Run(Release, "control-management-wifi", input: new { enable = false }));
        Button("Abrir instruções de recuperação e configuração", () => Process.Start(new ProcessStartInfo(Path.Combine(Release, "app", "docs", "windows-native.html")) { UseShellExecute = true }));
        form.ShowDialog();
    }

    internal static int Run(string release, string action, string? package = null, object? input = null, string? cleanupList = null)
    {
        string trust = WritePublicTrust(release);
        try
        {
            var info = new ProcessStartInfo(Path.Combine(release, "python", "python.exe")) { WorkingDirectory = Path.Combine(release, "app"), UseShellExecute = false, CreateNoWindow = true, RedirectStandardError = true, RedirectStandardOutput = true };
            foreach (string arg in new[] { "-s", "-B", "-m", "native_windows.cli", action, "--trust", trust }) info.ArgumentList.Add(arg);
            if (input != null) {
                info.ArgumentList.Add("--request-stdin");
                info.RedirectStandardInput = true;
                info.StandardInputEncoding = new System.Text.UTF8Encoding(false);
            }
            if (package != null) { info.ArgumentList.Add("--package"); info.ArgumentList.Add(package); }
            if (cleanupList != null) { info.ArgumentList.Add("--cleanup-list"); info.ArgumentList.Add(cleanupList); }
            info.Environment["GVA_NATIVE_CHANNEL"] = Channel;
            info.Environment["PYTHONUTF8"] = "1"; info.Environment["PYTHONIOENCODING"] = "utf-8";
            info.StandardErrorEncoding = System.Text.Encoding.UTF8; info.StandardOutputEncoding = System.Text.Encoding.UTF8;
            using var process = Process.Start(info)!;
            var output = process.StandardOutput.ReadToEndAsync();
            var errors = process.StandardError.ReadToEndAsync();
            if (input != null) { process.StandardInput.Write(JsonSerializer.Serialize(input)); process.StandardInput.Close(); }
            process.WaitForExit();
            if (process.ExitCode != 0) throw new UserError(errors.GetAwaiter().GetResult().Trim());
            return 0;
        }
        finally { File.Delete(trust); }
    }

    static int Wizard(string package, Func<string>? publish = null)
    {
        string release = Path.Combine(package, "payload");
        int InstallWithValidatedAccount(string source, string action, string bundle, object input) {
            if (publish != null) {
                Run(source, "validate-account", bundle, input);
                bundle = publish();
                source = Path.Combine(bundle, "payload");
            }
            return Run(source, action, bundle, input);
        }
        if (CanResumeInitial) return ResumeInitial(release, package);
        if (CanResumeCredentials(Path.Combine(package, "package.json"))) {
            if (MessageBox.Show("Retomar a proteção das credenciais com o mesmo pacote? Os serviços ficam bloqueados até concluir.", "Retomar atualização", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) != DialogResult.Yes) return 1;
            return AutomaticUpdate(release, package);
        }
        if (Interrupted) {
            if (!WizardOperation.RecoveryAwaitingApproval(Root))
                MessageBox.Show("Há manutenção interrompida. A recuperação preserva a instalação e exige uma cópia autenticada anterior à atualização.", "Recuperação assistida", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return RecoveryWizard.Show(release, true, package) ? 20 : 1;
        }
        // Recovery has its own authenticated package gate and never bypasses it.
        if (!File.Exists(Path.Combine(Root, "installation.json")) || (State.TryGetProperty("uninstalled", out var removed) && removed.GetBoolean())) {
            using var choice = new Form { Text = "Gestão Vertente Aveludada", Width = 520, Height = 220, StartPosition = FormStartPosition.CenterScreen };
            var fresh = new Button { Text = "Instalação nova / repor programa", Left = 30, Top = 25, Width = 440, Height = 50 };
            var restore = new Button { Text = "Recuperar cópia de segurança", Left = 30, Top = 90, Width = 440, Height = 50 };
            choice.Controls.Add(fresh); choice.Controls.Add(restore);
            fresh.Click += (_, _) => choice.DialogResult = DialogResult.No;
            restore.Click += (_, _) => choice.DialogResult = DialogResult.Yes;
            var selected = choice.ShowDialog();
            if (selected == DialogResult.Yes) return RecoveryWizard.Show(release, true, package, publish) ? 0 : 1;
            if (selected != DialogResult.No) return 1;
        }
        if (InstallerAction(package) == "repair") return AutomaticUpdate(release, package, "repair");
        Run(release, "verify", package: package); // No service/data changes before verification.
        bool updating = File.Exists(Path.Combine(Root, "installation.json"));
        if (updating && !(State.TryGetProperty("uninstalled", out var wasRemoved) && wasRemoved.GetBoolean()))
            return AutomaticUpdate(release, package);
        if (Channel == "synthetic" && !updating) {
            int? demoResult = SyntheticDemoWizard.Show(Channel, Root, package, InstallWithValidatedAccount,
                (username, password) => Run(release, "validate-account", package, new { username, password }));
            if (demoResult.HasValue) return demoResult.Value;
        }
        using var form = new Form { Text = updating ? "Atualizar Gestão Vertente Aveludada" : "Preparar Gestão Vertente Aveludada", Width = 600, Height = 540, StartPosition = FormStartPosition.CenterScreen, FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false };
        var flow = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, AutoScroll = true, Padding = new Padding(18) };
        form.Controls.Add(flow);
        var status = new Label { Dock = DockStyle.Fill, Text = "Preencha os dados e prepare a instalação.", AutoEllipsis = true };
        var progress = new ProgressBar { Dock = DockStyle.Bottom, Style = ProgressBarStyle.Marquee, Visible = false };
        var feedback = new Panel { Dock = DockStyle.Top, Height = 78, Padding = new Padding(12) };
        feedback.Controls.Add(status); feedback.Controls.Add(progress); form.Controls.Add(feedback); feedback.BringToFront();
        using var phaseTimer = new System.Windows.Forms.Timer { Interval = 500 };
        phaseTimer.Tick += (_, _) => status.Text = WizardOperation.Phase(Root);
        void Label(string text) => flow.Controls.Add(new Label { Text = text, Width = 535, Height = 40 });
        TextBox Field(string label, bool secret = false) { Label(label); var field = new TextBox { Width = 530, UseSystemPasswordChar = secret }; flow.Controls.Add(field); return field; }
        Label(updating ? "Será criado e restaurado um backup de ensaio antes das migrações. Se falhar, o arranque fica bloqueado para recuperação." : "Instala serviços privados PostgreSQL 17, aplicação e backups. Só a informática necessita de privilégios de administrador. Não abre portas da firewall.");
        var recovering = new CheckBox { Text = "Recuperar um backup numa instalação isolada NOVA", Width = 530 };
        if (!updating) flow.Controls.Add(recovering);
        var archive = updating ? null : Field("Ficheiro .gvabackup (apenas para recuperação)");
        if (!updating) { var chooseArchive = new Button { Text = "Escolher backup…", Width = 180 }; chooseArchive.Click += (_, _) => { using var d = new OpenFileDialog { Filter = "Backup cifrado|*.gvabackup" }; if (d.ShowDialog() == DialogResult.OK) archive!.Text = d.FileName; }; flow.Controls.Add(chooseArchive); }
        RecoveryOriginAnchor? originAnchor = null;
        if (!updating) {
            var chooseAnchor = RecoveryEvidenceDialogs.OriginAnchorButton(form, anchor => originAnchor = anchor);
            chooseAnchor.Visible = false;
            recovering.CheckedChanged += (_, _) => chooseAnchor.Visible = recovering.Checked;
            flow.Controls.Add(chooseAnchor);
        }
        var user = updating ? null : Field("Nome da conta de administrador da aplicação");
        var password = updating ? null : Field("Palavra-passe da conta (mínimo 12 caracteres)", true);
        var confirm = updating ? null : Field("Confirmar palavra-passe", true);
        var key = Field(updating ? "Chave privada de recuperação (ficheiro guardado separadamente)" : "Novo ficheiro para a chave de recuperação num suporte empresarial autorizado");
        var browse = new Button { Text = "Escolher ficheiro…", Width = 180 };
        browse.Click += (_, _) => { if (updating || recovering.Checked) { using var d = new OpenFileDialog { Filter = "Chave de recuperação|*.pem" }; if (d.ShowDialog() == DialogResult.OK) key.Text = d.FileName; } else { using var d = new SaveFileDialog { Filter = "Chave de recuperação|*.pem", FileName = "GVA-recuperacao.pem", OverwritePrompt = true }; if (d.ShowDialog() == DialogResult.OK) key.Text = d.FileName; } };
        flow.Controls.Add(browse);
        var phrase = Field(updating ? "Frase da chave de recuperação" : "Nova frase de recuperação (mínimo 16 caracteres); guarde-a separadamente", true);
        var phraseConfirm = updating ? null : Field("Confirmar frase de recuperação", true);
        var demo = new CheckBox { Text = "Instalação com dados fictícios para validação", Checked = true, Enabled = Channel != "synthetic", Width = 530 }; if (!updating) flow.Controls.Add(demo);
        var ports = new FlowLayoutPanel { FlowDirection = FlowDirection.TopDown, Width = 530, Height = 120, Visible = false };
        var httpPort = new NumericUpDown { Minimum = 1024, Maximum = 65535, Value = 8765, Width = 150 };
        var dbPort = new NumericUpDown { Minimum = 1024, Maximum = 65535, Value = 55432, Width = 150 };
        if (!updating) {
            var advanced = new CheckBox { Text = "Portas locais alternativas (informática)", Width = 530 };
            advanced.CheckedChanged += (_, _) => ports.Visible = advanced.Checked;
            ports.Controls.Add(new Label { Text = "Aplicação — sempre apenas neste computador", Width = 500 }); ports.Controls.Add(httpPort);
            ports.Controls.Add(new Label { Text = "PostgreSQL — sempre apenas neste computador", Width = 500 }); ports.Controls.Add(dbPort);
            flow.Controls.Add(advanced); flow.Controls.Add(ports);
        }
        var button = new Button { Text = updating ? "Verificar backup e atualizar" : "Preparar instalação", Width = 260, Height = 40 };
        flow.Controls.Add(button);
        button.Click += async (_, _) => {
            if (!updating && !recovering.Checked && (password!.Text != confirm!.Text || phrase.Text != phraseConfirm!.Text)) { MessageBox.Show("As palavras-passe não coincidem."); return; }
            // Read every control on the UI thread BEFORE scheduling the worker.
            var request = new Dictionary<string, object?> { ["username"] = user?.Text, ["password"] = password?.Text, ["synthetic"] = demo.Checked, ["recovery_key"] = key.Text, ["recovery_password"] = phrase.Text };
            if (!updating) { request["http_port"] = (int)httpPort.Value; request["db_port"] = (int)dbPort.Value; }
            bool isRecovery = recovering.Checked;
            if (isRecovery) {
                request["archive"] = archive!.Text;
                if (originAnchor != null) request["origin_anchor"] = originAnchor;
            }
            string action = isRecovery ? "recover" : updating ? "update" : "install";
            phaseTimer.Start();
            bool success = await WizardOperation.Execute(form, button, progress, status,
                () => Task.Run(() => {
                    if (!isRecovery) return InstallWithValidatedAccount(release, action, package, request);
                    string bundle = publish?.Invoke() ?? package;
                    return Run(Path.Combine(bundle, "payload"), action, bundle, request);
                }),
                error => error is UserError && !string.IsNullOrWhiteSpace(error.Message) ? error.Message : "A operação falhou. Preserve os dados e contacte a informática. Categoria: " + error.GetType().Name);
            phaseTimer.Stop();
            if (success) {
                MessageBox.Show(form, isRecovery ? WizardOperation.IsolatedRecovery : "Operação concluída. Dados e chaves conservados. Abra a aplicação pelo atalho.", "Gestão Vertente Aveludada");
                form.DialogResult = DialogResult.OK; form.Close();
            } else MessageBox.Show(form, status.Text, Installed ? "Preparação interrompida — dados preservados" : "Reveja os campos e tente novamente", MessageBoxButtons.OK, MessageBoxIcon.Error);
        };
        return form.ShowDialog() == DialogResult.OK ? 0 : 1;
    }

    static int ResumeInitial(string release, string package)
    {
        using var form = new Form { Text = "Retomar primeira instalação sintética", Width = 620, Height = 535, StartPosition = FormStartPosition.CenterScreen };
        var flow = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(18), AutoScroll = true };
        form.Controls.Add(flow);
        void Label(string text, int height = 25) => flow.Controls.Add(new Label { Text = text, Width = 550, Height = height });
        TextBox Field(string text, bool secret = false) { Label(text); var field = new TextBox { Width = 540, UseSystemPasswordChar = secret }; flow.Controls.Add(field); return field; }
        Label("Use a chave cifrada e a frase de recuperação originais. A retoma conserva a base, a identidade e o cofre existentes. Só é permitida antes de haver contas ou movimentos.", 58);
        var user = Field("Nome da conta inicial");
        var password = Field("Nova palavra-passe administrativa", true);
        var confirm = Field("Repita a nova palavra-passe administrativa", true);
        var key = Field("Chave de recuperação original");
        var browse = new Button { Text = "Escolher chave…", Width = 200 };
        flow.Controls.Add(browse);
        browse.Click += (_, _) => { using var dialog = new OpenFileDialog { Filter = "Chave cifrada|*.pem" }; if (dialog.ShowDialog(form) == DialogResult.OK) key.Text = dialog.FileName; };
        var phrase = Field("Frase de recuperação original", true);
        var button = new Button { Text = "Verificar e retomar instalação sintética", Width = 320 };
        var progress = new ProgressBar { Width = 540, Style = ProgressBarStyle.Marquee, Visible = false };
        var status = new Label { Width = 550, Height = 72 };
        flow.Controls.Add(button); flow.Controls.Add(progress); flow.Controls.Add(status);
        button.Click += async (_, _) => {
            if (password.Text != confirm.Text) { status.Text = "As palavras-passe administrativas não coincidem."; return; }
            var input = new { username = user.Text, password = password.Text, recovery_key = key.Text, recovery_password = phrase.Text, confirmed = true };
            bool success = await WizardOperation.Execute(form, button, progress, status,
                () => Task.Run(() => Run(release, "resume-initial", package, input)),
                error => error is UserError ? error.Message : "Retoma interrompida. Preserve o diário, a instalação e a chave original e contacte a informática.");
            if (success) { form.DialogResult = DialogResult.OK; form.Close(); }
            else MessageBox.Show(form, status.Text, "Retoma em pausa", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        };
        return form.ShowDialog() == DialogResult.OK ? 0 : 1;
    }

    static int AutomaticUpdate(string release, string package, string action = "update")
    {
        bool repairing = action == "repair";
        using var form = new Form { Text = repairing ? "Reposição do programa — Gestão Vertente Aveludada" : "A atualizar Gestão Vertente Aveludada", Width = 600, Height = 230, StartPosition = FormStartPosition.CenterScreen };
        var status = new Label { Dock = DockStyle.Top, Height = 100, Text = repairing ? "A verificar a cópia e a repor o programa. Aguarde…" : "A preparar uma cópia verificada e a atualizar. Aguarde…" };
        var progress = new ProgressBar { Dock = DockStyle.Top, Style = ProgressBarStyle.Marquee, Visible = false };
        var operation = new Button { Visible = false };
        form.Controls.Add(progress); form.Controls.Add(status); form.Controls.Add(operation);
        using var timer = new System.Windows.Forms.Timer { Interval = 500 };
        timer.Tick += (_, _) => status.Text = WizardOperation.Phase(Root);
        bool complete = false;
        form.Shown += async (_, _) => {
            timer.Start();
            complete = await WizardOperation.Execute(form, operation, progress, status,
                () => Task.Run(() => Run(release, action, package: package)),
                e => e is UserError ? e.Message : "Atualização interrompida. Preserve os dados e contacte a informática.");
            timer.Stop();
            if (!complete) MessageBox.Show(form, status.Text, repairing ? "Reposição não concluída" : "Atualização não concluída", MessageBoxButtons.OK, MessageBoxIcon.Error);
            form.Close();
        };
        form.ShowDialog();
        return complete ? 0 : 1; // Only NSIS shows Terminar after verified activation.
    }

}

sealed class UserError(string message) : Exception(message);

sealed class Dashboard : Form
{
    public Dashboard()
    {
        Text = "Gestão Vertente Aveludada"; Width = 560; Height = 340; StartPosition = FormStartPosition.CenterScreen;
        using var iconStream = new FileStream(Path.Combine(Program.Release, "app/static/branding/copo-com-vida.ico"), FileMode.Open);
        using var originalIcon = new Icon(iconStream);
        Icon = (Icon)originalIcon.Clone();
        var layout = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, Padding = new Padding(20) }; Controls.Add(layout);
        layout.Controls.Add(new Label { Text = "Gestão Vertente Aveludada — versão " + Program.State.GetProperty("version").GetString(), Width = 500, Height = 40 });
        string backup = Path.Combine(Program.Root, "runtime/backup/last-success.txt");
        string serviceStatus = WizardOperation.RecoveryAwaitingApproval(Program.Root)
            ? WizardOperation.Phase(Program.Root)
            : File.Exists(Path.Combine(Program.Root, "maintenance.json")) ? "Manutenção em curso ou pendente. Confirme o estado com a informática."
            : File.Exists(backup) ? "Existe um registo de backup anterior. A informática deve verificar cópias e restauros regularmente."
            : "Confirme com a informática a configuração e a última cópia de segurança.";
        layout.Controls.Add(new Label { Text = serviceStatus, Width = 500, Height = 55 });
        var open = new Button { Text = "Abrir a aplicação", Width = 250, Height = 45 };
        open.Click += (_, _) => { try {
            if (File.Exists(Path.Combine(Program.Root, "maintenance.json"))) throw new UserError(
                WizardOperation.RecoveryAwaitingApproval(Program.Root) ? WizardOperation.RecoveryPendingApproval : "Instalação em manutenção. Contacte a informática; não apague dados.");
            using var pg = new ServiceController("GVAPostgres17"); using var web = new ServiceController("GVAWeb");
            if (pg.Status != ServiceControllerStatus.Running || web.Status != ServiceControllerStatus.Running) throw new UserError("Os serviços estão a iniciar ou indisponíveis. Aguarde e contacte a informática se persistir.");
            Process.Start(new ProcessStartInfo("http://127.0.0.1:" + Program.State.GetProperty("http_port").GetInt32() + "/") { UseShellExecute = true });
        } catch (Exception error) { MessageBox.Show(error is UserError ? error.Message : "Não foi possível abrir. Contacte a informática."); } };
        layout.Controls.Add(open);
        var backupButton = new Button { Text = "Cópias de segurança / recuperar", Width = 250, Height = 40 };
        backupButton.Click += (_, _) => Process.Start(new ProcessStartInfo(Environment.ProcessPath!, "--maintenance") { UseShellExecute = true }); layout.Controls.Add(backupButton);
    }
}

sealed class NativeService : ServiceBase
{
    readonly string kind;
    Process? child;
    bool IsGateway => kind is "publisher" or "receiver" or "wifi";
    volatile bool stopping;
    string stopFile = "";
    public NativeService(string kind)
    { this.kind = kind; ServiceName = kind switch { "postgres" => "GVAPostgres17", "web" => "GVAWeb", "backup" => "GVABackup", "publisher" => "GVAPublisher", "receiver" => "GVASheetReceiver", "wifi" => "GVAManagementWifi", _ => throw new ArgumentException("Serviço inválido") }; CanShutdown = true; }
    protected override void OnStart(string[] args)
    {
        try {
            if (IsGateway) GatewayJob.Enter(ServiceName);
            StartChild();
        }
        catch {
            if (IsGateway) Environment.Exit(1067);
            throw;
        }
    }

    void StartChild()
    {
        RequestAdditionalTime(120000);
        stopFile = Path.Combine(Program.Root, "runtime", kind, "stop-" + Guid.NewGuid().ToString("N"));
        var info = new ProcessStartInfo(Path.Combine(Program.Release, "python/python.exe")) { WorkingDirectory = Path.Combine(Program.Release, "app"), UseShellExecute = false, CreateNoWindow = true, RedirectStandardError = true };
        foreach (var arg in new[] { "-s", "-B", "-m", "native_windows.cli", "service", "--kind", kind, "--stop-file", stopFile }) info.ArgumentList.Add(arg);
        info.Environment["GVA_NATIVE_CHANNEL"] = Program.Channel;
        info.Environment["PYTHONUTF8"] = "1"; info.Environment["PYTHONIOENCODING"] = "utf-8";
        info.StandardErrorEncoding = System.Text.Encoding.UTF8;
        child = Process.Start(info)!;
        string errorFile = Path.Combine(Program.Root, "runtime", kind, "last-error.txt");
        child.ErrorDataReceived += (_, e) => { if (e.Data != null) try { if (!File.Exists(errorFile) || new System.IO.FileInfo(errorFile).Length < 131072) File.AppendAllText(errorFile, e.Data + Environment.NewLine); } catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { } };
        child.BeginErrorReadLine();
        child.Exited += (_, _) => {
            if (stopping) return;
            if (IsGateway) Environment.Exit(1067);
            ExitCode = 1067;
            Stop();
        };
        child.EnableRaisingEvents = true;
        var deadline = DateTime.UtcNow.AddSeconds(kind == "postgres" ? 240 : 100);
        var extend = DateTime.UtcNow;
        while (!File.Exists(stopFile + ".ready"))
        {
            if (DateTime.UtcNow >= extend) { RequestAdditionalTime(30000); extend = DateTime.UtcNow.AddSeconds(20); }
            if (child.HasExited) throw new UserError("O serviço terminou durante o arranque. Consulte runtime/" + kind + "/last-error.txt; preserve os dados.");
            if (DateTime.UtcNow > deadline) {
                // Cooperative stop only. Never kill an initializing PostgreSQL.
                File.WriteAllText(stopFile, "stop"); ExitCode = 1067;
                throw new UserError("O arranque excedeu o limite; foi pedido encerramento seguro. Preserve os dados e o diário.");
            }
            Thread.Sleep(200);
        }
    }
    protected override void OnStop()
    {
        stopping = true;
        try { StopChild(); }
        catch {
            if (IsGateway) Environment.Exit(1067);
            throw;
        }
    }

    void StopChild()
    {
        try { RequestAdditionalTime(100000); } catch (InvalidOperationException) { /* Windows shutdown; WAL remains durable. */ }
        File.WriteAllText(stopFile, "stop");
        // Never forcibly kill the database. PostgreSQL fast shutdown rolls back only
        // uncommitted work and flushes confirmed WAL before its process exits.
        if (child != null && !child.WaitForExit(90000)) { ExitCode = 1; throw new UserError("Encerramento excedeu o tempo; preserve os dados."); }
        File.Delete(stopFile);
        File.Delete(stopFile + ".ready");
    }
    protected override void OnShutdown() => OnStop();
}

static class Authenticode
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct FileInfo { public uint size; [MarshalAs(UnmanagedType.LPWStr)] public string path; public IntPtr file; public IntPtr subject; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct TrustData { public uint size; public IntPtr policy; public IntPtr sip; public uint ui; public uint revocation; public uint choice; public IntPtr file; public uint state; public IntPtr stateData; public IntPtr url; public uint flags; public uint context; public IntPtr signature; }
    [DllImport("wintrust.dll", ExactSpelling = true)] static extern int WinVerifyTrust(IntPtr hwnd, ref Guid action, ref TrustData data);
    internal static void Verify(string path, string expected)
    {
        var file = new FileInfo { size = (uint)Marshal.SizeOf<FileInfo>(), path = Path.GetFullPath(path) };
        IntPtr pointer = Marshal.AllocHGlobal(Marshal.SizeOf<FileInfo>());
        try {
            Marshal.StructureToPtr(file, pointer, false);
            var data = new TrustData { size = (uint)Marshal.SizeOf<TrustData>(), ui = 2, revocation = 1, choice = 1, file = pointer, flags = 0x80 };
            var action = new Guid("00AAC56B-CD44-11d0-8CC2-00C04FC295EE");
            if (WinVerifyTrust(new IntPtr(-1), ref action, ref data) != 0) throw new UserError("O instalador não tem uma assinatura Authenticode válida e confiável.");
            var cert = new X509Certificate2(X509Certificate.CreateFromSignedFile(path));
            if (!cert.GetCertHashString(HashAlgorithmName.SHA256).Equals(expected, StringComparison.OrdinalIgnoreCase)) throw new UserError("O certificado do instalador não pertence ao editor autorizado.");
        } finally { Marshal.DestroyStructure<FileInfo>(pointer); Marshal.FreeHGlobal(pointer); }
    }
}
