# Sample logs

Made-up plan and apply logs in the shape CI systems produce, to try `gen` without a
stack of your own. Resource names and IDs are fictional.

| File | What it shows |
|---|---|
| `azure-devops-plan.log` | An Azure DevOps plan log: timestamps, ANSI colours, CRLF line ends, a data source, a `for_each` key, and resources that need `secret` and `inject` |
| `aws-apply.log` | An apply log: resources created, replaced (both ways) and destroyed during the run, and one change that failed and is therefore still pending |

```bash
tfstate-rescue gen examples/sample-logs/azure-devops-plan.log demo
tfstate-rescue gen examples/sample-logs/aws-apply.log demo
cat demo.tsv demo.baseline
```

`gen` only reads the log and writes three text files. It does not call Terraform.
