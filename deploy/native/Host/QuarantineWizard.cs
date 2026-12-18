using System.Text.Json;

namespace GVA;

internal static class QuarantineWizard
{
    internal static int Show(string package)
    {
        string release = Path.Combine(package, "payload");
        using var form = new Form { Text = "Quarentena da primeira instalação sintética", Width = 680, Height = 470, StartPosition = FormStartPosition.CenterScreen };
        var flow = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(18) };
        form.Controls.Add(flow);
        flow.Controls.Add(new Label { Width = 610, Height = 64, Text = "Selecione o inventário de isolamento do DDN. A pré-visualização verifica a instalação e a atividade do DDN antes de pedir confirmação. O PEM e a frase de recuperação ficam fora deste processo." });
        var button = new Button { Width = 270, Text = "Selecionar inventário e pré-visualizar" };
        var progress = new ProgressBar { Width = 610, Style = ProgressBarStyle.Marquee, Visible = false };
        var status = new Label { Width = 610, Height = 120 };
        flow.Controls.Add(button); flow.Controls.Add(progress); flow.Controls.Add(status);
        button.Click += async (_, _) => {
            using var file = new OpenFileDialog { Filter = "Inventário de isolamento|*.json" };
            if (file.ShowDialog(form) != DialogResult.OK) return;
            bool completed = false;
            await WizardOperation.Execute(form, button, progress, status, async () => {
                if (new FileInfo(file.FileName).Length > 12000) throw new UserError("O inventário é demasiado grande.");
                using var ddn = JsonDocument.Parse(File.ReadAllBytes(file.FileName));
                var plan = await Task.Run(() => RecoveryWizard.Run(release, "quarantine-preview", new { ddn = ddn.RootElement }, package));
                string instance = plan.GetProperty("instance").GetString()!;
                using var confirmation = new Form { Text = "Confirmar quarentena sintética", Width = 650, Height = 440, StartPosition = FormStartPosition.CenterParent };
                var details = new TextBox { Dock = DockStyle.Top, Height = 240, Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
                    Text = "Identidade: " + instance + "\r\nManifesto: " + plan.GetProperty("manifest").GetString() +
                    "\r\nCópia a guardar: " + plan.GetProperty("bytes").GetInt64() + " bytes\r\n" +
                    string.Join("\r\n", plan.GetProperty("paths").EnumerateArray().Select(p => p.GetString())) +
                    "\r\nDDN observado nas portas 55433/8100/8447/8480. Confirme que o inventário cobre os dados, certificados e backups.\r\nDigite a identidade completa para confirmar a cópia e quarentena.\r\nMantenha o PEM original no seu suporte externo." };
                var typed = new TextBox { Dock = DockStyle.Bottom };
                var confirm = new Button { Text = "Confirmar quarentena", Enabled = false, Dock = DockStyle.Bottom, DialogResult = DialogResult.OK };
                typed.TextChanged += (_, _) => confirm.Enabled = typed.Text == instance;
                confirmation.Controls.Add(details); confirmation.Controls.Add(confirm); confirmation.Controls.Add(typed);
                if (confirmation.ShowDialog(form) != DialogResult.OK || typed.Text != instance) return;
                var result = await Task.Run(() => RecoveryWizard.Run(release, "quarantine-execute", new {
                    ddn = ddn.RootElement, token = plan.GetProperty("token").GetString(), confirmed_instance = instance
                }, package));
                completed = true;
                MessageBox.Show(form, "Quarentena verificada em " + result.GetProperty("quarantine").GetString() +
                    "\nFeche este instalador. Abra o mesmo 1.0.0 em modo normal para criar uma instalação nova com novos segredos.");
            }, error => error is UserError ? error.Message : "A quarentena foi bloqueada. Preserve a instalação e o registo e contacte a informática.");
            if (completed) { form.DialogResult = DialogResult.OK; form.Close(); }
        };
        return form.ShowDialog() == DialogResult.OK ? 21 : 1;
    }
}
