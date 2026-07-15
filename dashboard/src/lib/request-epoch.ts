/** Prevent an older async leaderboard request from committing after a newer one. */
export class RequestEpoch {
  private value = 0;

  begin(): number {
    this.value += 1;
    return this.value;
  }

  isCurrent(epoch: number): boolean {
    return epoch === this.value;
  }
}
