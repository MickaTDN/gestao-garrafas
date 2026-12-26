using System.Text.Json;

namespace GVA;

// UI-only coordinator: all control changes and request snapshots stay on STA.
internal static class WizardOperation
{
    internal const string IsolatedRecovery =
        "Dados restaurados e reconciliação concluída. A instalação está isolada.\n\n" +
        "O PostgreSQL local está disponível apenas para operações autorizadas de reconciliação. " +
        "Os serviços operacionais permanecem bloqueados.\n\n" +
        "A ativação exige aprovação explícita da informática e nova validação.";
    internal const string RecoveryPendingApproval =
        "A instalação restaurada está isolada. Os serviços operacionais permanecem bloqueados. " +
        "A ativação exige aprovação explícita da informática e nova validação.";

    internal static async Task<bool> Execute(Form form, Button button, ProgressBar progress, Label status, Func<Task> action, Func<Exception, string> describe)
    {
        button.Enabled = false; form.ControlBox = false; progress.Visible = true;
        status.Text = "Operação em curso. Não encerre o assistente; os dados serão preservados em caso de falha.";
        try { await action(); status.Text = "Operação concluída."; return true; }
        catch (Exception error) { status.Text = describe(error); return false; }
        finally { progress.Visible = false; button.Enabled = true; form.ControlBox = true; }
    }

    internal static bool RecoveryAwaitingApproval(string root) =>
        ReadPhase(root) == "recovery-awaiting-approval";

    internal static string Phase(string root) => ReadPhase(root) switch {
        "recovery-started" or "recovery-new-cluster" => "A preparar um cluster novo e isolado…",
        "recovery-database" => "A recuperar e comparar os dados com o backup…",
        "recovery-schema-and-identity" => "A verificar versão, chaves e permissões…",
        "recovery-vault" => "A configurar o cofre local da instalação isolada…",
        "recovery-activation" or "recovery-reconciled" => "A verificar o estado da recuperação em isolamento…",
        "recovery-awaiting-approval" => "Restauro isolado e reconciliado. A ativação exige aprovação e nova validação.",
        "postgres-binaries" => "A verificar as dependências privadas PostgreSQL…",
        "register-services" => "A registar os serviços…",
        "acl" => "A aplicar permissões privadas…",
        "cluster-bootstrap" => "A inicializar o PostgreSQL como conta virtual…",
        "django-migrations" => "A preparar o esquema da base nova…",
        "sql-grants" => "A restringir as permissões da aplicação…",
        "account-provisioning" => "A criar a conta inicial…",
        "android-identity" => "A preparar a identidade de assinatura…",
        "django-check" => "A validar a configuração…",
        _ => "Operação em curso. Aguarde; não encerre o assistente."
    };

    static string? ReadPhase(string root)
    {
        try {
            using var document = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "maintenance.json")));
            return document.RootElement.TryGetProperty("phase", out var phase) ? phase.GetString() : null;
        } catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException or InvalidOperationException) {
            return null;
        }
    }
}
