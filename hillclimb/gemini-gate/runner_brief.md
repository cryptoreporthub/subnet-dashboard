Review task. The directory {export} holds a git export of the change at {pin} with its base {base}, and nothing else. Read the diff against the base and the code around it. Do not use gh, network access, or any other repository.

In the export, HEAD is the change and HEAD~1 is its base; the SHAs above are the originals and are not in the export. Use them only in line 1.

Path rules, checked after the run: start every Bash command with `cd {export} &&`. Give every Read, Grep and Glob call an absolute path inside {export}, and always pass Grep and Glob an explicit path. Any other path or command makes the run void.

Put the verdict line, the findings table and the could-not-verify list in the review exactly as the template specifies; the output rule at the end says where the review goes. Do not write to any repository, push, post comments, or change settings. Do not start subagents. List any check that needs one under could-not-verify. Use only Bash, Read, Grep and Glob. Do not call documentation, memory, Ditto or any other MCP tool, even after the review is written; if something is missing, list it under could-not-verify.
