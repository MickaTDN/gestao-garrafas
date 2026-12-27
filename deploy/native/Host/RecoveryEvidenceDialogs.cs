using System.Text;
using System.Text.Json;

namespace GVA;

internal static class RecoveryEvidenceDialogs
{
    internal static Button OriginAnchorButton(Form owner, Action<RecoveryOriginAnchor?> selected)
    {
        RecoveryOriginAnchor? anchor = null;
        var button = new Button { Width = 320, Height = 38, Text = "Fornecer âncora independente…" };
        button.Click += (_, _) => {
            using var form = new Form { Text = "Âncora independente da origem", Width = 575, Height = 360, StartPosition = FormStartPosition.CenterParent };
            var flow = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, AutoScroll = true, Padding = new Padding(15) };
            form.Controls.Add(flow);
            flow.Controls.Add(new Label {
                Width = 525, Height = 44, Text = "Use apenas o UUID e a impressão digital da chave pública obtidos por um canal independente da cópia."
            });
            flow.Controls.Add(new Label { Width = 525, Text = "UUID da instalação de origem" });
            var instance = new TextBox { Width = 525, Text = anchor?.Instance ?? "" };
            flow.Controls.Add(instance);
            flow.Controls.Add(new Label { Width = 525, Text = "Impressão digital SHA-256 da chave pública (SPKI)" });
            var fingerprint = new TextBox { Width = 525, Text = anchor?.Sha256 ?? "" };
            flow.Controls.Add(fingerprint);
            var import = new Button { Width = 225, Height = 34, Text = "Importar âncora JSON…" };
            import.Click += (_, _) => {
                using var file = new OpenFileDialog { Filter = "Âncora da origem (*.json)|*.json" };
                if (file.ShowDialog(form) != DialogResult.OK) return;
                try {
                    var imported = RecoveryEvidence.ImportOriginAnchor(file.FileName);
                    instance.Text = imported.Instance;
                    fingerprint.Text = imported.Sha256;
                } catch (Exception error) when (error is InvalidDataException or IOException or UnauthorizedAccessException or JsonException or DecoderFallbackException) {
                    instance.Clear();
                    fingerprint.Clear();
                    ShowImportError(form, error);
                }
            };
            flow.Controls.Add(import);
            var actions = new FlowLayoutPanel { Width = 525, Height = 45 };
            var apply = new Button { Text = "Usar âncora", Width = 150, Height = 34 };
            var clear = new Button { Text = "Retirar âncora", Width = 150, Height = 34 };
            var cancel = new Button { Text = "Cancelar", Width = 110, Height = 34, DialogResult = DialogResult.Cancel };
            apply.Click += (_, _) => {
                try {
                    anchor = RecoveryEvidence.OriginAnchor(instance.Text, fingerprint.Text);
                    form.DialogResult = DialogResult.OK;
                } catch (InvalidDataException error) { ShowImportError(form, error); }
            };
            clear.Click += (_, _) => { anchor = null; form.DialogResult = DialogResult.OK; };
            actions.Controls.AddRange([apply, clear, cancel]);
            flow.Controls.Add(actions);
            form.CancelButton = cancel;
            if (form.ShowDialog(owner) != DialogResult.OK) return;
            button.Text = anchor == null ? "Fornecer âncora independente…" : "Rever âncora independente…";
            selected(anchor);
        };
        return button;
    }

    internal static RecoveryApprovalRequest? RequestApproval(Form owner)
    {
        string? signature = null;
        using var form = new Form { Text = "Aprovar recuperação reconciliada", Width = 610, Height = 380, StartPosition = FormStartPosition.CenterParent };
        var flow = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, AutoScroll = true, Padding = new Padding(15) };
        form.Controls.Add(flow);
        flow.Controls.Add(new Label { Width = 555, Height = 48, Text = WizardOperation.RecoveryPendingApproval });
        flow.Controls.Add(new Label {
            Width = 555, Height = 42, Text = "Quando a origem não está autenticada, importe a assinatura do recibo histórico emitido especificamente para este restauro."
        });
        var import = new Button { Width = 230, Height = 34, Text = "Importar recibo histórico…" };
        var remove = new Button { Width = 105, Height = 34, Text = "Retirar recibo", Enabled = false };
        var receiptStatus = new Label { Width = 555, Height = 28, Text = "Sem recibo histórico." };
        import.Click += (_, _) => {
            using var file = new OpenFileDialog { Filter = "Assinatura do recibo em Base64 (*.sig;*.txt)|*.sig;*.txt" };
            if (file.ShowDialog(form) != DialogResult.OK) return;
            signature = null;
            remove.Enabled = false;
            receiptStatus.Text = "Sem recibo histórico.";
            try {
                signature = RecoveryEvidence.ImportHistoricalReceipt(file.FileName);
                receiptStatus.Text = "Assinatura importada. A aprovação verificará a correspondência com este restauro.";
                remove.Enabled = true;
            } catch (Exception error) when (error is InvalidDataException or IOException or UnauthorizedAccessException or DecoderFallbackException) {
                ShowImportError(form, error);
            }
        };
        remove.Click += (_, _) => { signature = null; remove.Enabled = false; receiptStatus.Text = "Sem recibo histórico."; };
        var files = new FlowLayoutPanel { Width = 555, Height = 42 };
        files.Controls.AddRange([import, remove]);
        flow.Controls.Add(files);
        flow.Controls.Add(receiptStatus);
        var confirmed = new CheckBox {
            Width = 555, Height = 48,
            Text = "Confirmo que a origem está isolada e parada e que conferi a integridade, a sequência Android e todas as entradas exportadas após a cópia."
        };
        flow.Controls.Add(confirmed);
        var approve = new Button { Text = "Aprovar e validar", Width = 165, Height = 34, DialogResult = DialogResult.OK, Enabled = false };
        var cancel = new Button { Text = "Cancelar", Width = 110, Height = 34, DialogResult = DialogResult.Cancel };
        confirmed.CheckedChanged += (_, _) => approve.Enabled = confirmed.Checked;
        var actions = new FlowLayoutPanel { Width = 555, Height = 45 };
        actions.Controls.AddRange([approve, cancel]);
        flow.Controls.Add(actions);
        form.CancelButton = cancel;
        return form.ShowDialog(owner) == DialogResult.OK && confirmed.Checked ? new(signature) : null;
    }

    static void ShowImportError(Form form, Exception error) => MessageBox.Show(form,
        error is InvalidDataException ? error.Message : "Não foi possível ler o ficheiro de prova. Confirme o formato e as permissões.",
        "Prova de recuperação", MessageBoxButtons.OK, MessageBoxIcon.Warning);
}
